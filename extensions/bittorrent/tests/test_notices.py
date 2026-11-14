"""The rqbit license notice stays with the extension, not with the core."""

from __future__ import annotations

from pathlib import Path

EXT = Path(__file__).resolve().parents[1]


def test_rqbit_notice_is_listed_and_present() -> None:
    notices = (EXT / "THIRD_PARTY_NOTICES.md").read_text()
    assert "rqbit" in notices
    assert "Apache-2.0" in notices
    rqbit_notice = (EXT / "licenses" / "rqbit-NOTICE.txt").read_text()
    assert "Igor Katson" in rqbit_notice
    assert "Apache" in rqbit_notice
