from __future__ import annotations

from typing import Any, Protocol

from bittorrent_ext.matching import CONFIDENCE_THRESHOLD, analog, hires, score_candidate


class SourceAdapter(Protocol):
    name: str

    def discover(self, track: dict[str, Any]) -> list[dict[str, Any]]: ...


class SourceResolver:
    def __init__(self, adapters: list[SourceAdapter]) -> None:
        self.adapters = adapters

    def candidates(
        self, track: dict[str, Any], requested: str = "", local_only: bool = False
    ) -> list[dict[str, Any]]:
        """Candidates across adapters, in order and no further than necessary.

        Adapters are ordered by cost: first local index, then
        live indexer. As soon as a confident candidate is found, subsequent ones
        are not queried — otherwise a song already found locally would pay with
        a trip to the tracker. This is not savings for the sake of savings: live indexer
        answers in 5.3 s, and a fixture track on the phone stopped playing within
        the allotted eight seconds even though it had a source immediately.

        Backup candidates are not lost: they are provided by the same adapter as the
        primary one, and source fallback operates within its results.

        `local_only` — advance preparation: only local list, without adapters
        that query trackers (`remote`). Otherwise a queue of ten songs
        would become a queue to a single Prowlarr.
        """
        hits: list[dict[str, Any]] = []
        for adapter in self.adapters:
            if local_only and getattr(adapter, "remote", False):
                continue
            found = list(adapter.discover(track))
            for hit in found:
                # `exact` is set by an adapter that found the record by the
                # `track_id` itself rather than words: no names to match there.
                hit["confidence"] = (
                    1.0 if hit.get("exact") else score_candidate(track, hit, requested=requested)
                )
            hits.extend(found)
            if any(hit["confidence"] >= CONFIDENCE_THRESHOLD for hit in hits):
                break
        # Among those passing the threshold, digital comes before vinyl rip: for Chris Norman
        # "Stumblin' In", all five passed with 0.82, and a 1978 single with needle noise was first.
        # Next to this — hi-res after standard version of the same song: file is 3–6 times
        # heavier, starts slower, and is more often corrupt. It is not discarded:
        # if there is no other release, it plays.
        hits.sort(
            key=lambda item: (
                item["confidence"] >= CONFIDENCE_THRESHOLD,
                not analog(item),
                not hires(item),
                item["confidence"],
            ),
            reverse=True,
        )
        return hits

    def resolve(self, track: dict[str, Any], requested: str = "") -> dict[str, Any] | None:
        ranked = self.candidates(track, requested=requested)
        if not ranked or ranked[0]["confidence"] < CONFIDENCE_THRESHOLD:
            return None
        return ranked[0]
