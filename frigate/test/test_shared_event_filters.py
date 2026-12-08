"""Tests for shared event filter clauses."""

import json
import re
import unittest
from unittest.mock import patch

from peewee import Expression, SqliteDatabase

from frigate.api.event import _build_shared_filter_clauses
from frigate.models import Event


class TestSharedEventFilters(unittest.TestCase):
    def setUp(self) -> None:
        self.db = SqliteDatabase(":memory:")
        self.db.register_function(
            lambda pattern, value: (
                value is not None and re.search(pattern, value) is not None
            ),
            "regexp",
            2,
        )
        self.db.connect()
        self.addCleanup(self.db.close)

        # Only the columns used by the helper are needed. Queries are bound
        # to this database explicitly, leaving the application model untouched.
        self.db.execute_sql(
            "CREATE TABLE event ("
            "id TEXT PRIMARY KEY, sub_label TEXT, zones JSON, data JSON)"
        )
        events = [
            (
                "bob",
                "Bob",
                ["driveway"],
                {"recognized_license_plate": "ABC123", "vehicle_color": "red"},
            ),
            (
                "first",
                "BOB, Alice",
                ["driveway", "porch"],
                {"recognized_license_plate": "ABC999", "vehicle_color": "blue"},
            ),
            (
                "middle",
                "Alice, Bob, Carol",
                ["porch"],
                {"recognized_license_plate": "XYZ789", "vehicle_color": "red"},
            ),
            (
                "last",
                "Alice, bOb",
                ["driveway"],
                {"recognized_license_plate": "XYZ000", "vehicle_color": "red"},
            ),
            (
                "bobby",
                "Bobby",
                ["driveway_extra"],
                {"recognized_license_plate": "ABC1234", "vehicle_color": "green"},
            ),
            ("unlabeled", None, [], {}),
            ("null_plate", "Carol", [], {"recognized_license_plate": None}),
            (
                "unicode_upper",
                "ÉLODIE",
                ["garden"],
                {"recognized_license_plate": "OTHER"},
            ),
            (
                "unicode_lower",
                "élodie",
                ["garden"],
                {"recognized_license_plate": "other"},
            ),
        ]
        self.db.connection().executemany(
            "INSERT INTO event (id, sub_label, zones, data) VALUES (?, ?, ?, ?)",
            [
                (
                    event_id,
                    label,
                    json.dumps(zones),
                    json.dumps(data, separators=(",", ":")),
                )
                for event_id, label, zones, data in events
            ],
        )

    def _build_clauses(self, **filters: str) -> list[Expression]:
        arguments = {
            "sub_labels": "all",
            "attributes": "all",
            "zones": "all",
            "recognized_license_plate": "all",
        }
        arguments.update(filters)
        return _build_shared_filter_clauses(**arguments)

    def _matching_ids(self, **filters: str) -> set[str]:
        clauses = self._build_clauses(**filters)
        query = Event.select(Event.id).bind(self.db)
        if clauses:
            query = query.where(*clauses)
        return {event_id for (event_id,) in query.tuples()}

    def test_all_filters_disabled(self) -> None:
        with patch("frigate.api.event._build_attribute_filter_clause") as build:
            self.assertEqual(self._build_clauses(), [])
            build.assert_not_called()

    def test_each_active_filter_adds_one_clause(self) -> None:
        filters = {
            "sub_labels": "Bob,Carol,None",
            "attributes": "red,blue",
            "zones": "driveway,porch,None",
            "recognized_license_plate": "ABC123,^XYZ,None",
        }
        for name, value in filters.items():
            with self.subTest(filter=name):
                self.assertEqual(len(self._build_clauses(**{name: value})), 1)
        self.assertEqual(len(self._build_clauses(**filters)), 4)

    def test_repeated_calls_do_not_share_clauses(self) -> None:
        first = self._build_clauses(sub_labels="Bob")
        second = self._build_clauses(zones="driveway")
        self.assertIsNot(first, second)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertEqual(self._build_clauses(), [])

    def test_sub_labels_match_case_and_joined_labels(self) -> None:
        for label in ("bob", "BOB", "Bob"):
            with self.subTest(label=label):
                self.assertEqual(
                    self._matching_ids(sub_labels=label),
                    {"bob", "first", "middle", "last"},
                )

    def test_multiple_sub_labels_use_or(self) -> None:
        self.assertEqual(
            self._matching_ids(sub_labels="Bob,Carol"),
            {"bob", "first", "middle", "last", "null_plate"},
        )

    def test_none_sub_label_matches_null(self) -> None:
        self.assertEqual(self._matching_ids(sub_labels="None"), {"unlabeled"})

    def test_none_and_ordinary_sub_labels_use_or(self) -> None:
        self.assertEqual(
            self._matching_ids(sub_labels="None,Bob"),
            {"unlabeled", "bob", "first", "middle", "last"},
        )

    def test_non_ascii_sub_labels_preserve_case(self) -> None:
        for label, expected in (
            ("Élodie", {"unicode_upper"}),
            ("élodie", {"unicode_lower"}),
        ):
            with self.subTest(label=label):
                self.assertEqual(self._matching_ids(sub_labels=label), expected)

    def test_attributes_append_delegated_clause(self) -> None:
        expected = Event.id == "bob"
        with patch(
            "frigate.api.event._build_attribute_filter_clause", return_value=expected
        ) as build:
            clauses = self._build_clauses(attributes="red,blue")
            build.assert_called_once_with("red,blue")
            self.assertEqual(len(clauses), 1)
            self.assertIs(clauses[0], expected)

    def test_attributes_skip_none_clause(self) -> None:
        with patch(
            "frigate.api.event._build_attribute_filter_clause", return_value=None
        ) as build:
            self.assertEqual(self._build_clauses(attributes=" "), [])
            build.assert_called_once_with(" ")

    def test_blank_attributes_add_no_clause(self) -> None:
        for attributes in ("", " , , "):
            with self.subTest(attributes=attributes):
                self.assertEqual(self._build_clauses(attributes=attributes), [])

    def test_multiple_attributes_use_or(self) -> None:
        self.assertEqual(
            self._matching_ids(attributes="red,blue"),
            {"bob", "first", "middle", "last"},
        )

    def test_zone_matches_array_member_not_partial_name(self) -> None:
        self.assertEqual(self._matching_ids(zones="driveway"), {"bob", "first", "last"})

    def test_multiple_zones_use_or(self) -> None:
        self.assertEqual(
            self._matching_ids(zones="driveway,garden"),
            {"bob", "first", "last", "unicode_upper", "unicode_lower"},
        )

    def test_none_zone_matches_empty_array(self) -> None:
        self.assertEqual(self._matching_ids(zones="None"), {"unlabeled", "null_plate"})

    def test_none_and_ordinary_zones_use_or(self) -> None:
        self.assertEqual(
            self._matching_ids(zones="None,porch"),
            {"unlabeled", "null_plate", "first", "middle"},
        )

    def test_license_plate_matches_exactly_and_is_case_sensitive(self) -> None:
        for plate, expected in (
            ("ABC123", {"bob"}),
            ("abc123", set()),
            ("OTHER", {"unicode_upper"}),
        ):
            with self.subTest(plate=plate):
                self.assertEqual(
                    self._matching_ids(recognized_license_plate=plate), expected
                )

    def test_multiple_exact_license_plates_use_or(self) -> None:
        self.assertEqual(
            self._matching_ids(recognized_license_plate="ABC123,XYZ789"),
            {"bob", "middle"},
        )

    def test_license_plate_regex_patterns(self) -> None:
        for pattern, expected in (
            ("^ABC123$", {"bob"}),
            ("ABC...$", {"bob", "first"}),
            ("XYZ[0-9][0-9][0-9]", {"middle", "last"}),
            ("ABC12?3$", {"bob"}),
            ("XYZ0+$", {"last"}),
            ("XYZ0*$", {"last"}),
        ):
            with self.subTest(pattern=pattern):
                self.assertEqual(
                    self._matching_ids(recognized_license_plate=pattern), expected
                )

    def test_exact_and_regex_license_plates_use_or(self) -> None:
        self.assertEqual(
            self._matching_ids(recognized_license_plate="ABC123,^XYZ"),
            {"bob", "middle", "last"},
        )

    def test_none_license_plate_matches_null_and_missing_key(self) -> None:
        self.assertEqual(
            self._matching_ids(recognized_license_plate="None"),
            {"unlabeled", "null_plate"},
        )

    def test_none_exact_and_regex_license_plates_use_or(self) -> None:
        self.assertEqual(
            self._matching_ids(recognized_license_plate="None,ABC123,^XYZ"),
            {"unlabeled", "null_plate", "bob", "middle", "last"},
        )

    def test_all_active_filter_categories_use_and(self) -> None:
        self.assertEqual(
            self._matching_ids(
                sub_labels="Bob",
                attributes="red",
                zones="driveway",
                recognized_license_plate="ABC123,ABC999,XYZ789",
            ),
            {"bob"},
        )

    def test_conflicting_filters_match_no_events(self) -> None:
        self.assertEqual(self._matching_ids(sub_labels="Bob", zones="garden"), set())
