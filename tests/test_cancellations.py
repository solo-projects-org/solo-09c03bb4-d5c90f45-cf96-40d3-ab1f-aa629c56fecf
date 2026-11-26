"""Tests for per-tab supersession and cooperative bounds cancellation.

Covers the requirements for repeated street-switching submissions:

* the highest sequence number seen for a browser tab is retained, so a late
  older request is rejected even after the newer request has completed;
* different tab identifiers never cancel each other;
* a newer same-tab request aborts the in-flight denominator search and the
  aborted response never contains partial bounds;
* the legacy JSON API without tab identity is unchanged;
* every comparison still reads its own effective snapshot.
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from meal_subsidy import create_app  # noqa: E402
from meal_subsidy import services as services_module  # noqa: E402
from meal_subsidy.bounds import (  # noqa: E402
    BoundsCancelled,
    StreetCounts,
    compare_streets,
)
from meal_subsidy.cancellations import (  # noqa: E402
    ComparisonRegistry,
    ComparisonSuperseded,
)
from meal_subsidy.services import comparison_registry, import_csv, submit_callbacks  # noqa: E402


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.registry = ComparisonRegistry()

    def test_higher_sequence_replaces_and_signals_older_event(self):
        first_event = self.registry.register("tab-a", 1)
        self.assertFalse(first_event.is_set())

        second_event = self.registry.register("tab-a", 2)
        self.assertTrue(first_event.is_set(), "newer submission must cancel the older one")
        self.assertFalse(second_event.is_set())

    def test_late_request_is_rejected_even_after_newer_completed(self):
        self.registry.register("tab-a", 2)
        self.registry.complete("tab-a", 2)

        with self.assertRaises(ComparisonSuperseded) as caught:
            self.registry.register("tab-a", 1)
        self.assertTrue(caught.exception.late)
        self.assertEqual(caught.exception.latest_seq, 2)

        # Re-sending the same (already used) sequence is stale as well.
        with self.assertRaises(ComparisonSuperseded):
            self.registry.register("tab-a", 2)

        # A genuinely newer sequence still proceeds.
        event = self.registry.register("tab-a", 3)
        self.assertFalse(event.is_set())
        self.assertEqual(self.registry.latest_seq("tab-a"), 3)

    def test_different_tabs_never_cancel_each_other(self):
        event_a = self.registry.register("tab-a", 1)
        event_b = self.registry.register("tab-b", 1)
        event_b2 = self.registry.register("tab-b", 2)

        self.assertFalse(event_a.is_set(), "another tab's submission must not cancel tab-a")
        self.assertTrue(event_b.is_set())
        self.assertFalse(event_b2.is_set())

        # tab-a can even retransmit its (for tab-a) latest sequence only once;
        # more importantly its sequence space is independent.
        self.assertEqual(self.registry.latest_seq("tab-a"), 1)
        self.assertEqual(self.registry.latest_seq("tab-b"), 2)


class BoundsCancellationTests(unittest.TestCase):
    def test_event_set_before_loop_raises_without_partial_result(self):
        streets = {
            "A": StreetCounts("A", total=10, g=10),
            "B": StreetCounts("B", total=10, g=10),
        }
        event = threading.Event()
        event.set()
        with self.assertRaises(BoundsCancelled):
            compare_streets(streets, 8, "A", "B", cancel_event=event)

    def test_event_set_mid_search_aborts(self):
        n = 150_000
        streets = {
            "A": StreetCounts("A", total=n, g=n),
            "B": StreetCounts("B", total=n, g=n),
        }
        event = threading.Event()
        timer = threading.Timer(0.15, event.set)
        timer.start()
        try:
            started = time.monotonic()
            with self.assertRaises(BoundsCancelled):
                compare_streets(streets, 120_000, "A", "B", cancel_event=event)
            elapsed = time.monotonic() - started
        finally:
            timer.cancel()
        # The abort happens shortly after the timer, well before the full
        # multi-second denominator search would finish.
        self.assertLess(elapsed, 1.0)

    def test_unset_event_does_not_change_results(self):
        streets = {
            "A": StreetCounts("A", total=3, a=1, g=2),
            "B": StreetCounts("B", total=2, b=1, g=1),
        }
        event = threading.Event()
        cancelled = compare_streets(streets, 4, "A", "B", cancel_event=event)
        plain = compare_streets(streets, 4, "A", "B")
        self.assertEqual(cancelled.min_value, plain.min_value)
        self.assertEqual(cancelled.max_value, plain.max_value)


class HttpInterleavingTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="subsidy-cancel-", suffix=".db")
        os.close(fd)
        os.unlink(self.db_path)
        self.app = create_app({"DATABASE_PATH": self.db_path, "TESTING": True})
        self.client = self.app.test_client()
        comparison_registry.reset()

    def tearDown(self):
        comparison_registry.reset()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self.db_path + suffix)
            except FileNotFoundError:
                pass

    def _load_sample(self):
        response = self.client.post("/api/sample/load")
        self.assertEqual(response.status_code, 200)

    def test_legacy_json_api_without_tab_identity_is_unchanged(self):
        self._load_sample()
        response = self.client.get(
            "/api/compare?street1=人民路街道&street2=建设路街道"
        )
        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["min"]["text"], "-7/15")
        self.assertEqual(data["max"]["text"], "4/5")
        self.assertEqual(data["revision"], 1)

    def test_late_older_request_skips_bounds_via_http(self):
        self._load_sample()
        newer = self.client.get(
            "/api/compare?street1=人民路街道&street2=湖滨街道&tab_id=tab-x&seq=2"
        )
        self.assertEqual(newer.status_code, 200)
        self.assertTrue(newer.get_json()["ok"])

        # The older request arrives (or is retried) after seq 2 completed:
        # it must be skipped and must not carry any bounds.
        late = self.client.get(
            "/api/compare?street1=人民路街道&street2=建设路街道&tab_id=tab-x&seq=1"
        )
        self.assertEqual(late.status_code, 409)
        body = late.get_json()
        self.assertFalse(body["ok"])
        self.assertTrue(body["superseded"])
        self.assertTrue(body["late"])
        self.assertNotIn("min", body)
        self.assertNotIn("max", body)

    def test_parallel_different_tabs_both_complete(self):
        self._load_sample()
        outcomes = {}

        def worker(tab_id):
            response = self.client.get(
                "/api/compare?street1=人民路街道&street2=建设路街道"
                f"&tab_id={tab_id}&seq=1"
            )
            outcomes[tab_id] = (response.status_code, response.get_json()["ok"])

        threads = [threading.Thread(target=worker, args=(tid,)) for tid in ("tab-a", "tab-b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(
            outcomes,
            {"tab-a": (200, True), "tab-b": (200, True)},
        )

    def test_newer_request_aborts_in_flight_older_search_without_partial_bounds(self):
        # A large blank dataset makes the denominator search long enough
        # (several seconds) that the second submission reliably reaches the
        # server while the first is still inside its loop.
        per_street = 300_000
        csv_text = "户号,街道,是否有资格,是否领取\n" + "".join(
            f"H{i:07d},街A,,\n" for i in range(per_street)
        ) + "".join(
            f"J{i:07d},街B,,\n" for i in range(per_street)
        )
        import_csv(self.db_path, csv_text, per_street)

        outcomes = {}
        first_inside = threading.Event()
        original_compare = services_module.compare_streets

        def instrumented_compare(streets, total, s1, s2, revision=None, cancel_event=None):
            if cancel_event is not None and not first_inside.is_set():
                first_inside.set()
            return original_compare(
                streets,
                total,
                s1,
                s2,
                revision=revision,
                cancel_event=cancel_event,
            )

        services_module.compare_streets = instrumented_compare
        try:
            def older_request():
                response = self.client.get(
                    "/api/compare?street1=街A&street2=街B&tab_id=tab-busy&seq=1"
                )
                outcomes["old"] = (response.status_code, response.get_json())

            thread = threading.Thread(target=older_request)
            thread.start()
            self.assertTrue(
                first_inside.wait(timeout=10),
                "older comparison never entered the denominator search",
            )

            newer = self.client.get(
                "/api/compare?street1=街A&street2=街B&tab_id=tab-busy&seq=2"
            )
            thread.join(timeout=30)

            self.assertEqual(newer.status_code, 200)
            newer_body = newer.get_json()
            self.assertTrue(newer_body["ok"])
            self.assertIsNotNone(newer_body["min_value"])
            self.assertIsNotNone(newer_body["max_value"])

            old_status, old_body = outcomes["old"]
            self.assertEqual(old_status, 409)
            self.assertTrue(old_body["superseded"])
            self.assertFalse(old_body["late"], "in-flight abort is distinct from a late skip")
            # The aborted response must never expose partial bounds.
            self.assertNotIn("min", old_body)
            self.assertNotIn("max", old_body)
            self.assertNotIn("min_value", old_body)
        finally:
            services_module.compare_streets = original_compare

    def test_fragment_endpoint_returns_html_and_409_for_superseded(self):
        self._load_sample()
        ok = self.client.get(
            "/compare?street1=人民路街道&street2=建设路街道&tab_id=tab-f&seq=1",
            headers={"X-Compare-Fragment": "1"},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertIn("data-testid=\"min-value\"", ok.text)
        self.assertIn("data-testid=\"compare-revision\"", ok.text)

        stale = self.client.get(
            "/compare?street1=人民路街道&street2=建设路街道&tab_id=tab-f&seq=1",
            headers={"X-Compare-Fragment": "1"},
        )
        self.assertEqual(stale.status_code, 409)
        self.assertNotIn("min-value", stale.text)
        self.assertIn("compare-error", stale.text)

    def test_each_comparison_uses_its_own_snapshot_and_callbacks_still_commit(self):
        self._load_sample()
        first = self.client.get(
            "/api/compare?street1=人民路街道&street2=建设路街道&tab_id=tab-s&seq=1"
        )
        self.assertEqual(first.get_json()["revision"], 1)

        # A legal callback commits between two comparisons and bumps revision.
        callback = submit_callbacks(
            self.db_path,
            {"answers": [{"household_id": "H004", "eligible": "是"}]},
        )
        self.assertEqual(callback["revision"], 2)

        second = self.client.get(
            "/api/compare?street1=人民路街道&street2=建设路街道&tab_id=tab-s&seq=2"
        )
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.get_json()["revision"], 2, "new comparison must read the fresh snapshot")

    def test_malformed_sequence_is_rejected(self):
        self._load_sample()
        response = self.client.get(
            "/api/compare?street1=人民路街道&street2=建设路街道&tab_id=tab-m&seq=not-int"
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.get_json()["ok"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
