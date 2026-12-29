import logging
from datetime import datetime, timezone

import pytest

from utils.helpers import format_vn, parse_schedule_time
from utils.logger import SecretRedactionFormatter


def test_format_vn_converts_aware_and_naive_utc():
    aware = datetime(2026, 12, 19, 17, 30, tzinfo=timezone.utc)
    naive = datetime(2026, 12, 19, 17, 30)  # MongoDB trả datetime naive (UTC)
    assert format_vn(aware) == "2026-12-20 00:30 (giờ VN)"
    assert format_vn(naive) == format_vn(aware)


@pytest.mark.parametrize("raw", ["2026-12-20 15:30", "2026-12-20 15:30 VN", "2026-12-20 15:30 gmt+7",
                                 "2026-12-20 15:30 ICT"])
def test_schedule_time_defaults_to_vietnam_time(raw):
    assert parse_schedule_time(raw) == datetime(2026, 12, 20, 8, 30, tzinfo=timezone.utc)


def test_schedule_time_still_accepts_explicit_utc():
    assert parse_schedule_time("2026-12-20 15:30 UTC") == datetime(2026, 12, 20, 15, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize("raw", ["", "20/12/2026 15:30", "2026-12-20", "2026-13-40 10:00"])
def test_schedule_time_rejects_bad_input(raw):
    with pytest.raises(ValueError):
        parse_schedule_time(raw)


def test_log_timestamps_use_vietnam_time():
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "hi", (), None)
    record.created = datetime(2026, 12, 19, 0, 19, 12, tzinfo=timezone.utc).timestamp()
    record.msecs = 0
    rendered = SecretRedactionFormatter("%(asctime)s %(message)s").format(record)
    assert rendered.startswith("2026-12-19 07:19:12,000")
