# Apertono extensions

[Русская версия](README.ru.md)

Status: beta, version `v0.9.3-beta`, the same as the Apertonodo core.

Extensions for [Apertonodo](https://github.com/apertono), a private self-hosted music server (core: [github.com/reynikman/apertonodo](https://github.com/reynikman/apertonodo)). The core
knows nothing about where a file comes from; it talks to extensions over the HTTP contract in
`contracts/extension-api.md`. This repository holds five of them. Each is added by one command run in the
Apertonodo folder (`install.sh` there downloads this repository into `./extensions` on its own and adds the first three):

| Extension | What it does | One command |
|---|---|---|
| `extensions/folder` | Plays your own music folder (read only, `MUSIC_PATH` in `.env`). | `./scripts/extension.sh add folder` |
| `extensions/archive` | Finds and plays music from Internet Archive. | `./scripts/extension.sh add archive` |
| `extensions/lyrics` | Song lyrics from LRCLIB, kept locally. | `./scripts/extension.sh add lyrics` |
| `extensions/bittorrent` | Finds a release for a track, downloads it through an `rqbit` sidecar, serves the audio with Range. | `./scripts/extension.sh add bittorrent` |
| `extensions/rutracker` | Keeps its own release list in Postgres, refreshes seeder counts, answers release queries from the BitTorrent extension (adds `bittorrent` as well). | `./scripts/extension.sh add rutracker` |

`./scripts/extension.sh remove <name>` takes one off (its data volumes stay); `list` shows which are on. The script
puts `extensions/<name>/compose.yml` into `COMPOSE_FILE` and the address into `EXTENSIONS` in `.env`, starts
the services and asks nothing. After `add rutracker` it prints the one remaining step: loading the RuTracker dump
(`rutracker-YYYYMMDD.xml.xz`, which you obtain yourself).

## Your responsibility

`bittorrent` and `rutracker` fetch files from third-party sources. What you search for, download and play is your
decision and your responsibility. Check what the law of your country allows and what the source's rules
allow. The authors give no sources, no accounts and no content, and are not responsible for how you use the code.

## How the core finds an extension

Every extension has its own `compose.yml` with its service and companions (`bittorrent` brings `rqbit`).
The core asks the extensions listed in one environment variable, a comma-separated list of `name=url`:

```
EXTENSIONS=folder=http://folder:8080,bittorrent=http://bittorrent:8080
```

`name` matches `[a-z][a-z0-9-]{0,31}`, `url` is the address of the extension on the internal network. The core does
not publish the extension to the outside; neither does the extension (no host port, no authentication in v1).
`lyrics` is reached through `LYRICS_URL`, and `rutracker` only through `bittorrent`, so they are not in the list.
You do not edit these lines: `extension.sh` keeps them. What an extension needs (other extensions first, a
step after the start, a message at the end) it declares in `extensions/<name>/extension.env`.

Check that an extension follows the contract:

```bash
python3 scripts/extension_check.py --url http://localhost:8080
```

## Environment

BitTorrent (`bittorrent_ext`):

| Variable | Meaning | Default |
|---|---|---|
| `RQBIT_URL` | Address of the `rqbit` HTTP API | `http://rqbit:3030` |
| `RQBIT_OUTPUT` | Folder where `rqbit` writes (the same folder must be visible to the extension) | `$EXT_DATA_DIR/rqbit` |
| `RQBIT_DATA_ROOT`, `RQBIT_DATA_MOUNT` | The data path as `rqbit` sees it and as the extension sees it | `/data`, `/data/rqbit` |
| `RQBIT_PEER` | Optional fixed peer, for tests | none |
| `RQBIT_HTTP_PROXY` | Optional HTTP/HTTPS proxy passed as `HTTP_PROXY`/`HTTPS_PROXY` to `rqbit` (used by `rqbit`'s HTTP clients, including HTTP trackers; P2P peer TCP/UDP and DHT traffic stays direct; if the proxy is unreachable, `rqbit` HTTP API stays up while HTTP tracker announces fail until connectivity returns) | none |
| `RQBIT_NO_PROXY` | Comma-separated hostnames bypassed by `rqbit` HTTP proxy | `localhost,127.0.0.1,rqbit,bittorrent,books,rutracker,api,postgres` |
| `INDEX_URLS` | Comma-separated release indexes (for example the RuTracker extension) | none |
| `TORZNAB_URL`, `TORZNAB_APIKEY`, `TORZNAB_TIMEOUT_S` | Optional fallback Torznab indexer | none, none, `6` |
| `EXT_DATA_DIR` | State folder | `/data` |
| `PORT` | Listening port | `8080` |

The audiobook entry point `python -m bittorrent_ext.books_main` additionally needs `INDEX_URL` (one index).

RuTracker (`rutracker_ext`):

| Variable | Meaning | Default |
|---|---|---|
| `DATABASE_URL` | Postgres; the extension creates and uses its own schema | required |
| `RELEASE_INDEX_PROXY` | Proxy for the tracker API, if it is not reachable directly | none |
| `SEEDERS_CHECK_INTERVAL_S` | Seconds between seeder count refreshes | `3600` |
| `PORT` | Listening port | `8080` |

## Tests

```bash
bash scripts/extension_tests.sh folder       # also archive, lyrics
bash scripts/extension_tests.sh bittorrent   # downloads rqbit 9.0.1 into .tools/, needs libtorrent
DATABASE_URL=postgresql://user:pass@localhost:5432/test bash scripts/extension_tests.sh rutracker
```

The RuTracker tests create and drop their own databases, so `DATABASE_URL` (or `RUTRACKER_TEST_DATABASE_URL`) must
point to a Postgres account that may create databases. Each run makes a virtual environment in
`extensions/<name>/.venv`.

## License

See `LICENSE`. `rqbit` is a separate program under its own license: `extensions/bittorrent/licenses/rqbit-NOTICE.txt`.
