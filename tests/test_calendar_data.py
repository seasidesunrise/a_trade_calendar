import datetime
import hashlib
import importlib.util
import json
import os
import re
import sys
import types
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = REPO_ROOT / "a_trade_calendar"
CSV_PATH = PKG_DIR / "a_trade_calendar.csv"
MANIFEST_PATH = PKG_DIR / "manifest.json"
UPDATER_PATH = PKG_DIR / "updater.py"
CALENDAR_UTIL_PATH = PKG_DIR / "calendar_util.py"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 上证公告〔2024〕38号：2025 年休市安排
CLOSED_2025_RANGES = [
    ("2025-01-01", "2025-01-01"),  # 元旦
    ("2025-01-28", "2025-02-04"),  # 春节
    ("2025-04-04", "2025-04-06"),  # 清明节
    ("2025-05-01", "2025-05-05"),  # 劳动节
    ("2025-05-31", "2025-06-02"),  # 端午节
    ("2025-10-01", "2025-10-08"),  # 国庆节、中秋节
]

# 上证公告〔2025〕45号：2026 年休市安排
CLOSED_2026_RANGES = [
    ("2026-01-01", "2026-01-03"),  # 元旦（1 月 4 日为周日周末休市）
    ("2026-02-15", "2026-02-23"),  # 春节
    ("2026-04-04", "2026-04-06"),  # 清明节
    ("2026-05-01", "2026-05-05"),  # 劳动节
    ("2026-06-19", "2026-06-21"),  # 端午节
    ("2026-09-25", "2026-09-27"),  # 中秋节
    ("2026-10-01", "2026-10-07"),  # 国庆节
]

FIXED_HOLIDAYS = [
    "2025-02-04",
    "2025-05-05",
    "2026-02-23",
    "2026-05-04",
    "2026-05-05",
]

ADJACENT_OPEN_DAYS = [
    "2025-01-27",
    "2025-02-05",
    "2025-04-30",
    "2025-05-06",
    "2026-02-13",
    "2026-02-24",
    "2026-04-30",
    "2026-05-06",
]


def _expected_trade_days(year: int, closed_ranges: list[tuple[str, str]]) -> list[str]:
    closed: set[datetime.date] = set()
    for start_s, end_s in closed_ranges:
        d = datetime.date.fromisoformat(start_s)
        end = datetime.date.fromisoformat(end_s)
        while d <= end:
            closed.add(d)
            d += datetime.timedelta(days=1)

    result: list[str] = []
    d = datetime.date(year, 1, 1)
    end = datetime.date(year, 12, 31)
    while d <= end:
        if d.weekday() < 5 and d not in closed:
            result.append(d.isoformat())
        d += datetime.timedelta(days=1)
    return result


def _read_csv_dates() -> tuple[str, list[str]]:
    lines = CSV_PATH.read_text(encoding="utf-8").splitlines()
    return lines[0], lines[1:]


def _load_calendar_util_offline():
    """在不触发包 __init__ 联网或写缓存的前提下加载真实 calendar_util。"""
    import pandas  # noqa: F401 - 避免临时模块表清理误卸载 numpy/pandas C 扩展

    pkg_stub = types.ModuleType("a_trade_calendar")
    pkg_stub.__path__ = [str(PKG_DIR)]

    updater_spec = importlib.util.spec_from_file_location(
        "a_trade_calendar.updater", UPDATER_PATH
    )
    updater_mod = importlib.util.module_from_spec(updater_spec)
    updater_spec.loader.exec_module(updater_mod)

    util_spec = importlib.util.spec_from_file_location(
        "a_trade_calendar.calendar_util", CALENDAR_UTIL_PATH
    )
    util_mod = importlib.util.module_from_spec(util_spec)

    target_modules = {
        "a_trade_calendar": pkg_stub,
        "a_trade_calendar.updater": updater_mod,
        "a_trade_calendar.calendar_util": util_mod,
    }
    previous_modules = {k: sys.modules.get(k) for k in target_modules}

    try:
        sys.modules.update(target_modules)
        with (
            mock.patch.dict(
                os.environ, {"A_TRADE_CALENDAR_NO_UPDATE": "1"}, clear=False
            ),
            mock.patch.object(
                urllib.request,
                "urlopen",
                side_effect=AssertionError("测试期间禁止联网下载"),
            ),
            mock.patch.object(
                updater_mod,
                "_cache_dir",
                side_effect=AssertionError("测试期间禁止写入用户缓存目录"),
            ),
            mock.patch.object(
                updater_mod,
                "get_calendar_path",
                return_value=str(CSV_PATH),
            ) as mocked_get_path,
        ):
            util_spec.loader.exec_module(util_mod)
    finally:
        for name, old_mod in previous_modules.items():
            if old_mod is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old_mod

    if mocked_get_path.call_count != 1:
        raise AssertionError(
            f"期望加载 calendar_util 时调用一次 get_calendar_path，实际 {mocked_get_path.call_count}"
        )
    return util_mod


class TestCalendarData(unittest.TestCase):
    def test_csv_format_order_and_no_weekends(self):
        header, rows = _read_csv_dates()
        self.assertEqual(header, "dt")
        self.assertGreater(len(rows), 0)

        parsed: list[datetime.date] = []
        for row in rows:
            self.assertRegex(row, DATE_RE)
            d = datetime.date.fromisoformat(row)
            self.assertLess(d.weekday(), 5, f"交易日历不应包含周末: {row}")
            parsed.append(d)

        for prev, curr in zip(parsed, parsed[1:]):
            self.assertLess(prev, curr, f"日期必须严格升序且无重复: {prev} -> {curr}")

    def test_manifest_matches_csv_bytes(self):
        # manifest 按仓库发布的 LF 字节校验，兼容 Windows 自动检出 CRLF。
        raw = CSV_PATH.read_bytes().replace(b"\r\n", b"\n")
        manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

        self.assertEqual(set(manifest.keys()), {"version", "md5", "updated_at", "size"})
        self.assertIsInstance(manifest["version"], str)
        self.assertIsInstance(manifest["updated_at"], str)
        self.assertEqual(manifest["md5"], hashlib.md5(raw).hexdigest())
        self.assertEqual(manifest["size"], len(raw))

    def test_2025_matches_sse_official_schedule(self):
        _, rows = _read_csv_dates()
        actual_2025 = [r for r in rows if r.startswith("2025-")]
        expected_2025 = _expected_trade_days(2025, CLOSED_2025_RANGES)

        self.assertEqual(len(expected_2025), 243)
        self.assertEqual(actual_2025, expected_2025)

    def test_2026_matches_sse_official_schedule(self):
        _, rows = _read_csv_dates()
        actual_2026 = [r for r in rows if r.startswith("2026-")]
        expected_2026 = _expected_trade_days(2026, CLOSED_2026_RANGES)

        self.assertEqual(len(expected_2026), 242)
        self.assertEqual(actual_2026, expected_2026)

    def test_fixed_holidays_absent_and_neighbors_present(self):
        _, rows = _read_csv_dates()
        row_set = set(rows)

        for d in FIXED_HOLIDAYS:
            self.assertNotIn(d, row_set, f"法定休市日不应在交易日历中: {d}")
        for d in ADJACENT_OPEN_DAYS:
            self.assertIn(d, row_set, f"相邻开市日应在交易日历中: {d}")


class TestCalendarUtilHolidayBoundaries(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cal = _load_calendar_util_offline()

    def test_is_trade_date(self):
        for d in FIXED_HOLIDAYS:
            self.assertFalse(self.cal.is_trade_date(d), d)
        for d in ADJACENT_OPEN_DAYS:
            self.assertTrue(self.cal.is_trade_date(d), d)

    def test_get_pre_trade_date(self):
        cases = [
            ("2025-02-05", "2025-01-27"),
            ("2025-02-04", "2025-01-27"),
            ("2025-05-06", "2025-04-30"),
            ("2025-05-05", "2025-04-30"),
            ("2026-02-24", "2026-02-13"),
            ("2026-02-23", "2026-02-13"),
            ("2026-05-06", "2026-04-30"),
            ("2026-05-05", "2026-04-30"),
            ("2026-05-04", "2026-04-30"),
        ]
        for query_dt, expected in cases:
            with self.subTest(query_dt=query_dt):
                self.assertEqual(self.cal.get_pre_trade_date(query_dt), expected)

    def test_get_next_trade_date(self):
        cases = [
            ("2025-01-27", "2025-02-05"),
            ("2025-02-04", "2025-02-05"),
            ("2025-04-30", "2025-05-06"),
            ("2025-05-05", "2025-05-06"),
            ("2026-02-13", "2026-02-24"),
            ("2026-02-23", "2026-02-24"),
            ("2026-04-30", "2026-05-06"),
            ("2026-05-04", "2026-05-06"),
            ("2026-05-05", "2026-05-06"),
        ]
        for query_dt, expected in cases:
            with self.subTest(query_dt=query_dt):
                self.assertEqual(self.cal.get_next_trade_date(query_dt), expected)

    def test_get_trade_days_interval(self):
        cases = [
            ("2025-01-27", "2025-02-05", 0),
            ("2025-04-30", "2025-05-06", 0),
            ("2026-02-13", "2026-02-24", 0),
            ("2026-04-30", "2026-05-06", 0),
        ]
        for from_dt, to_dt, expected in cases:
            with self.subTest(from_dt=from_dt, to_dt=to_dt):
                self.assertEqual(
                    self.cal.get_trade_days_interval(from_dt, to_dt), expected
                )

    def test_get_trade_count(self):
        cases = [
            ("2025-01-28", "2025-02-04", 0),
            ("2025-05-01", "2025-05-05", 0),
            ("2026-02-15", "2026-02-23", 0),
            ("2026-05-01", "2026-05-05", 0),
            ("2025-01-27", "2025-02-05", 2),
            ("2025-04-30", "2025-05-06", 2),
            ("2026-02-13", "2026-02-24", 2),
            ("2026-04-30", "2026-05-06", 2),
            ("2025-01-01", "2025-12-31", 243),
            ("2026-01-01", "2026-12-31", 242),
        ]
        for from_dt, to_dt, expected in cases:
            with self.subTest(from_dt=from_dt, to_dt=to_dt):
                self.assertEqual(self.cal.get_trade_count(from_dt, to_dt), expected)

    def test_get_trade_days(self):
        cases = [
            ("2025-01-28", "2025-02-04", []),
            ("2025-05-01", "2025-05-05", []),
            ("2026-02-15", "2026-02-23", []),
            ("2026-05-01", "2026-05-05", []),
            ("2025-01-27", "2025-02-05", ["2025-01-27", "2025-02-05"]),
            ("2025-04-30", "2025-05-06", ["2025-04-30", "2025-05-06"]),
            ("2026-02-13", "2026-02-24", ["2026-02-13", "2026-02-24"]),
            ("2026-04-30", "2026-05-06", ["2026-04-30", "2026-05-06"]),
        ]
        for from_dt, to_dt, expected in cases:
            with self.subTest(from_dt=from_dt, to_dt=to_dt):
                self.assertEqual(
                    list(self.cal.get_trade_days(from_dt, to_dt)), expected
                )


if __name__ == "__main__":
    unittest.main()
