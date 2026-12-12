import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from automation import queue_positions  # noqa: E402

NOW = 1000.0


def it(iid, status="pending", created=0, available=0, series=None, kind="episode", source=None, prio=None):
    return {"id": iid, "status": status, "created_at": created, "available_at": available,
            "series_id": series, "kind": kind, "source": source, "priority_at": prio}


class QueuePositionsTests(unittest.TestCase):
    def test_running_batch_first_then_pending_by_arrival(self):
        items = [it("p2", created=20), it("c1", "converting", created=50), it("p1", created=10),
                 it("c0", "converting", created=40)]
        self.assertEqual(queue_positions(items, NOW), {"c0": 1, "c1": 2, "p1": 3, "p2": 4})

    def test_finished_items_get_no_number(self):
        items = [it(s, s) for s in ("converted", "done", "failed", "skipped")] + [it("p")]
        self.assertEqual(queue_positions(items, NOW), {"p": 1})

    def test_not_yet_available_goes_after_ready(self):
        items = [it("later", created=1, available=NOW + 600), it("ready", created=5)]
        self.assertEqual(queue_positions(items, NOW), {"ready": 1, "later": 2})

    def test_same_series_episodes_join_the_first_ones_batch(self):
        items = [it("a1", created=1, series=7), it("b1", created=2, series=9), it("a2", created=3, series=7),
                 it("m", created=4, kind="movie", series=None)]
        self.assertEqual(queue_positions(items, NOW), {"a1": 1, "a2": 2, "b1": 3, "m": 4})

    def test_batch_limit(self):
        items = [it(f"a{n}", created=n, series=7) for n in range(1, 4)] + [it("b", created=1.5, series=9)]
        self.assertEqual(queue_positions(items, NOW, batch_max=2), {"a1": 1, "a2": 2, "b": 3, "a3": 4})

    def test_automation_before_acervo_even_when_settling(self):
        items = [it("ac1", created=1, source="acervo"), it("ac2", created=2, source="acervo"),
                 it("auto", created=50, source="auto"), it("settling", created=60, available=NOW + 600)]
        self.assertEqual(queue_positions(items, NOW), {"auto": 1, "settling": 2, "ac1": 3, "ac2": 4})

    def test_prioritized_after_converting_last_pushed_first(self):
        items = [it("c", "converting", created=50), it("auto", created=1, source="auto"),
                 it("ac1", created=2, source="acervo", prio=100), it("m", created=3, kind="movie", prio=200)]
        self.assertEqual(queue_positions(items, NOW), {"c": 1, "m": 2, "ac1": 3, "auto": 4})

    def test_stopped_batch_resumes_right_after_the_item_it_waits_for(self):
        items = [it("auto_old", created=1, source="auto"), it("prio", created=5, prio=100),
                 dict(it("ac2", created=2, series=7, source="acervo"), resume_after=["prio"]),
                 dict(it("ac3", created=3, series=7, source="acervo"), resume_after=["prio"])]
        self.assertEqual(queue_positions(items, NOW), {"prio": 1, "ac2": 2, "ac3": 3, "auto_old": 4})

    def test_batch_running_at_restart_resumes_first(self):
        items = [it("auto", created=1, source="auto"),
                 dict(it("ac", created=2, source="acervo"), resume_after=[])]
        self.assertEqual(queue_positions(items, NOW), {"ac": 1, "auto": 2})

    def test_batch_mates_only_from_same_category(self):
        items = [it("a1", created=5, series=7, source="auto"), it("ac", created=1, series=7, source="acervo"),
                 it("a2", created=6, series=7, source="auto")]
        self.assertEqual(queue_positions(items, NOW), {"a1": 1, "a2": 2, "ac": 3})


class CategoryTests(unittest.TestCase):
    def test_category(self):
        from automation import item_category
        self.assertEqual(item_category({"source": "acervo"}), "acervo")
        self.assertEqual(item_category({"source": "auto"}), "auto")
        self.assertEqual(item_category({}), "auto")

    def test_acervo_blocked(self):
        from automation import acervo_blocked
        self.assertTrue(acervo_blocked([it("x", source="auto"), it("y", source="acervo")]))
        self.assertFalse(acervo_blocked([it("x", "converting"), it("y", source="acervo")]))
        self.assertFalse(acervo_blocked([it("x")], auto_can_start=False))


if __name__ == "__main__":
    unittest.main()
