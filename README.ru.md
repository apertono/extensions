# Расширения Apertono

[English version](README.md)

Статус: бета, версия `v0.9.5-beta`, как у ядра Apertonodo.

Расширения для [Apertonodo](https://github.com/apertono) — личного музыкального сервера, который вы
ставите у себя (ядро: [github.com/reynikman/apertonodo](https://github.com/reynikman/apertonodo)). Ядро не знает, откуда берётся файл: оно говорит с расширением по HTTP-договору
`contracts/extension-api.md`. В этом репозитории пять расширений. Каждое добавляется одной командой в папке
Apertonodo (`install.sh` сам скачивает этот репозиторий в `./extensions` и подключает первые три):

| Расширение | Что делает | Одна команда |
|---|---|---|
| `extensions/folder` | Играет вашу папку с музыкой (только чтение, `MUSIC_PATH` в `.env`). | `./scripts/extension.sh add folder` |
| `extensions/archive` | Находит и играет музыку из Internet Archive. | `./scripts/extension.sh add archive` |
| `extensions/lyrics` | Тексты песен с LRCLIB, хранятся у вас. | `./scripts/extension.sh add lyrics` |
| `extensions/bittorrent` | Находит раздачу для трека, скачивает через `rqbit` рядом, отдаёт звук с Range. | `./scripts/extension.sh add bittorrent` |
| `extensions/rutracker` | Держит свой список раздач в Postgres, обновляет число сидов, отвечает на запросы расширения BitTorrent (ставит и `bittorrent`). | `./scripts/extension.sh add rutracker` |

`./scripts/extension.sh remove <имя>` убирает расширение (его тома с данными остаются), `list` показывает
включённые. Скрипт кладёт `extensions/<имя>/compose.yml` в `COMPOSE_FILE`, а адрес — в `EXTENSIONS` в `.env`,
запускает сервисы и ничего не спрашивает. После `add rutracker` он печатает последний шаг: загрузку дампа
RuTracker (`rutracker-YYYYMMDD.xml.xz`, его вы получаете сами).

## Ваша ответственность

`bittorrent` и `rutracker` берут файлы из сторонних источников. Что вы ищете, скачиваете и слушаете — ваше решение и
ваша ответственность. Узнайте, что разрешает закон вашей страны и правила самого источника. Авторы не дают ни
источников, ни учётных записей, ни содержимого и не отвечают за то, как вы используете код.

## Как ядро находит расширение

У каждого расширения свой `compose.yml` с его сервисом и спутниками (`bittorrent` приносит `rqbit`).
Ядро спрашивает расширения из одной переменной окружения — список `имя=адрес` через запятую:

```
EXTENSIONS=folder=http://folder:8080,bittorrent=http://bittorrent:8080
```

`имя` — `[a-z][a-z0-9-]{0,31}`, `адрес` — где расширение слышно во внутренней сети. Наружу расширение не
выставляется (без порта на хосте, в v1 нет авторизации). `lyrics` ядро находит по `LYRICS_URL`, а `rutracker` —
только через `bittorrent`, поэтому их в списке нет. Эти строки вручную не правятся: их ведёт `extension.sh`. Что нужно расширению (другие расширения заранее, шаг
после запуска, сообщение в конце), оно объявляет в `extensions/<имя>/extension.env`.

Проверить, что расширение следует договору:

```bash
python3 scripts/extension_check.py --url http://localhost:8080
```

## Переменные окружения

BitTorrent (`bittorrent_ext`):

| Переменная | Что значит | По умолчанию |
|---|---|---|
| `RQBIT_URL` | Адрес HTTP API `rqbit` | `http://rqbit:3030` |
| `RQBIT_OUTPUT` | Папка, куда пишет `rqbit` (её же должно видеть расширение) | `$EXT_DATA_DIR/rqbit` |
| `RQBIT_DATA_ROOT`, `RQBIT_DATA_MOUNT` | Путь к данным глазами `rqbit` и глазами расширения | `/data`, `/data/rqbit` |
| `RQBIT_PEER` | Необязательный фиксированный пир, для тестов | нет |
| `RQBIT_HTTP_PROXY` | Необязательный HTTP/HTTPS-прокси, передаётся в `rqbit` как `HTTP_PROXY`/`HTTPS_PROXY` (используется HTTP-клиентами `rqbit`, включая HTTP-трекеры; P2P-трафик к пирам TCP/UDP и DHT остаются прямыми; при недоступности прокси HTTP API `rqbit` продолжает работать, а HTTP-анонсы трекеров не проходят до восстановления прокси) | нет |
| `RQBIT_NO_PROXY` | Список хостов через запятую в обход HTTP-прокси `rqbit` | `localhost,127.0.0.1,rqbit,bittorrent,books,rutracker,api,postgres` |
| `INDEX_URLS` | Списки раздач через запятую (например, расширение RuTracker) | нет |
| `TORZNAB_URL`, `TORZNAB_APIKEY`, `TORZNAB_TIMEOUT_S` | Необязательный запасной индексатор Torznab | нет, нет, `6` |
| `EXT_DATA_DIR` | Папка состояния | `/data` |
| `PORT` | Порт | `8080` |

Вход для аудиокниг `python -m bittorrent_ext.books_main` дополнительно требует `INDEX_URL` (один список).

RuTracker (`rutracker_ext`):

| Переменная | Что значит | По умолчанию |
|---|---|---|
| `DATABASE_URL` | Postgres; расширение создаёт и использует свою схему | обязательна |
| `RELEASE_INDEX_PROXY` | Прокси для API трекера, если напрямую он недоступен | нет |
| `SEEDERS_CHECK_INTERVAL_S` | Секунд между обновлениями числа сидов | `3600` |
| `PORT` | Порт | `8080` |

## Тесты

```bash
bash scripts/extension_tests.sh folder       # так же archive, lyrics
bash scripts/extension_tests.sh bittorrent   # скачает rqbit 9.0.1 в .tools/, нужен libtorrent
DATABASE_URL=postgresql://user:pass@localhost:5432/test bash scripts/extension_tests.sh rutracker
```

Тесты RuTracker сами создают и удаляют базы, поэтому `DATABASE_URL` (или `RUTRACKER_TEST_DATABASE_URL`) должен
указывать на учётную запись Postgres с правом создавать базы. Каждый запуск делает виртуальное окружение в
`extensions/<имя>/.venv`.

## Лицензия

См. `LICENSE`. `rqbit` — отдельная программа со своей лицензией: `extensions/bittorrent/licenses/rqbit-NOTICE.txt`.
