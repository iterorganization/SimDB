# Export simulations to SciCat

`simdb remote scicat-export` copies the metadata of the simulations on a SimDB server into a [SciCat](https://scicatproject.github.io/) catalogue. No data files are copied; SciCat records where they are stored. Every
simulation is exported whatever its status (including `failed`), except those
whose ingestion is still running or failed on the server; a later run picks
them up once ingestion has completed.

## Install

The exporter needs [Scitacean](https://www.scicatproject.org/scitacean/):

```bash
pip install 'imas-simdb[scicat]'
```

## Run the export

Get an API token from your SciCat instance and put it in `SCICAT_TOKEN` (or pass
it with `--scicat-token`), then:

```bash
export SCICAT_TOKEN=...
simdb remote iter scicat-export \
    --scicat-url https://scicat.example.org/api/v3 \
    --owner-group imas \
    --contact-email imas-support@iter.org \
    --dry-run
```

The SciCat URL must use HTTPS. Plain HTTP is only accepted for a SciCat running
on the same machine (`localhost`, `127.0.0.1` or `::1`), for testing.

`--dry-run` maps and validates every simulation without uploading anything.
Drop it to do the export. A progress bar shows each phase. Each simulation
takes one request to SimDB (eight run at once) and one to SciCat, so the first
export of a large server takes a few minutes. The command then prints how many
simulations were exported, skipped and failed, and exits with status 1 if any
failed.

Other options:

- `--owner`: SciCat `owner` for every dataset. By default each simulation's
  `uploaded_by` metadata is used.
- `--access-group`: add a SciCat `accessGroups` entry. Repeat for several groups.
- `--source-folder-host`: SciCat `sourceFolderHost`, e.g. the storage cluster.

## What is exported

Each simulation becomes one SciCat **derived** dataset:

| SciCat field | Taken from |
|---|---|
| `datasetName` | alias, or the UUID if there is no alias |
| `description` | `description` metadata |
| `owner` | `--owner`, else `uploaded_by` metadata |
| `creationTime` | simulation date |
| `creationLocation` | `SimDB <server URL>` |
| `sourceFolder` | deepest directory containing all outputs (inputs if there are no outputs); legacy IMAS URIs without `path=` are not used |
| `inputDatasets` | SciCat PIDs of the simulation's parents |
| `usedSoftware` | `code.name` and `code.version` metadata |
| `dataFormat` | `IMAS` if any output is IMAS data |
| `keywords` | `simdb` and `simdb:<uuid>` |
| `scientificMetadata` | all SimDB metadata, nested on `.`; ranges stay `{min, max}` |
| `scientificMetadata.simdb` | UUID, alias, server URL, input and output URIs, parent UUIDs, and `dropped_metadata` |

SciCat assigns its own PIDs, so the SimDB UUID is kept in
`scientificMetadata.simdb.uuid` and in the `simdb:<uuid>` keyword.

SciCat stores each dataset in MongoDB, which limits a document to
[16 MiB](https://www.mongodb.com/docs/current/reference/limits/). To stay well
under that, if a simulation's metadata is larger than 1 MB as JSON, its largest values (such as 2D arrays) are left out until it
fits. Their names are listed in `scientificMetadata.simdb.dropped_metadata`;
the full values stay in SimDB.

## Running it again

At the start, the exporter looks up the `simdb:<uuid>` keyword of every listed
simulation in SciCat, 50 simulations per query. Those found are skipped
without fetching them from SimDB, so a re-run only costs time for new
simulations. It does not update datasets that were exported earlier.

Parents are exported before their children, so a child's `inputDatasets` can
point at them. A parent that failed to export is left out of its child's
`inputDatasets`.

## Try it against a local SciCat

Scitacean can run a throw-away SciCat server in Docker, which is useful to try
the export before pointing it at a real catalogue. It needs Docker and the ports
3000, 8080 and 27017.

Generate the Docker Compose file in an empty directory and start the server.
Pass an absolute path to `configure`; a relative one breaks the volume mounts.

```bash
mkdir scicat-local && cd scicat-local
python -c "from pathlib import Path; from scitacean.testing.backend import configure; configure(Path.cwd() / 'docker-compose.yaml')"
docker compose -f docker-compose.yaml up -d
curl -s http://localhost:3000/api/v3/health   # repeat until it reports "ok"
```

Log in with the built-in `ingestor` account to get a token:

```bash
export SCICAT_TOKEN=$(curl -s -X POST http://localhost:3000/api/v3/auth/login \
    -H 'Content-Type: application/json' \
    -d '{"username": "ingestor", "password": "aman"}' \
    | python -c 'import sys, json; print(json.load(sys.stdin)["access_token"])')
```

Export to it with `--owner-group ingestor`. The `ingestor` account can only
create datasets owned by its own group; with any other group every simulation
fails with `403 Forbidden`.

```bash
simdb remote iter scicat-export \
    --scicat-url http://localhost:3000/api/v3 \
    --owner-group ingestor \
    --contact-email you@example.org
```

Running the same command again should report the simulations as skipped. Stop
the server and delete its data with:

```bash
docker compose -f docker-compose.yaml down -v
```
