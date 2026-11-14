# Torrent index contract (FT-593)

A short HTTP contract between the BitTorrent extension and whoever knows where the torrent listings are (the first
one is the RuTracker extension). The Apertonodo core does not take part in it: it talks only to BitTorrent, per `extension-api.md`.

```
core ──extension-api──▶ BitTorrent ──index-api──▶ RuTracker (own list of listings, seeder robot)
                                   └─Torznab────▶ Prowlarr (fallback)
```

BitTorrent asks the indexes one by one from `INDEX_URLS` (comma-separated), before Torznab — as today,
its own list of listings comes before Prowlarr.

## `GET /v1/health`
`200 {"ok": true}`.

## `POST /v1/candidates`
The request has exactly two fields:
```json
{"artist": "Glass Harbor", "title": "Northern Lights"}
```
Response `200`:
```json
{"items": [
  {"title": "(Rock) [CD] Glass Harbor - Low Tide - 2004, FLAC (tracks), lossless",
   "size": 400000000, "seeders": 9, "source_locator": "magnet:?xt=urn:btih:…", "analog": false}
]}
```
- `source_locator` — a magnet link without the tracker's personal key (hash and public trackers).
- `seeders` — a number or `null` (not checked yet); `size` — bytes or `null`.
- `analog` — digitized vinyl/cassette: on a tie it goes after the digital edition.
- Order — best first. An empty artist or title → `{"items": []}`; a missing field → `422`.
- Index unavailable or answering later than the timeout → BitTorrent treats the answer as empty and moves on to the next one.

## `GET /v1/catalog` and `POST /v1/has` (FT-748)
The same shapes as in `extension-api.md` (an export line with `genre` from `contracts/genres.txt`; `has` — up to 50 pairs).
Each index answers for its own listings; BitTorrent sits in front of the core: it streams the export, concatenating
the indexes from `INDEX_URLS` one after another, and `has` is `true` if at least one index said `true`. "Playing now" for an index means
there is a listing with seeders (as today, `seeders > 0`). The index names the genre: only it knows its own sections. An index without
these handles answers `404` — BitTorrent skips it in the export; if no index has an export (or there are no indexes),
BitTorrent itself answers the core with `404`, not "`200` and empty" — the core would take the emptiness for the truth. For `has`, silence is not "no": if not a single
index answers, BitTorrent answers the core with `503 unavailable` (the core then shows the songs as playable), not `false` for everything — otherwise
one failed index would hide the whole catalog.

## Log
Neither side writes the artist, the title, the listing heading or the magnet to the log (`docs/logs.md`).
