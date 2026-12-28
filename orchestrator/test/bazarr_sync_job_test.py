import unittest
from unittest.mock import MagicMock, patch

from app.jobs import BazarrSyncJob


class BazarrSyncJobTest(unittest.TestCase):
    def run_sync(self, result):
        store = MagicMock()
        with patch("app.bazarr.BazarrSyncService") as service:
            service.return_value.sync.return_value = result
            BazarrSyncJob(store).run("run-1")
        return store.update_run.call_args.kwargs

    def test_success_reports_mapping_counts(self):
        result = self.run_sync(
            {
                "matched": 10,
                "episodes": 11,
                "matched_series": 2,
                "series": 2,
                "matched_movies": 3,
                "movies": 3,
            }
        )
        self.assertEqual(result["state"], "completed")
        self.assertIsNone(result["error"])
        self.assertIn("Mapped 10/11 episodes", result["message"])

    def test_partial_failure_reports_deferred_work(self):
        result = self.run_sync(
            {
                "matched": 10,
                "episodes": 11,
                "matched_series": 1,
                "series": 2,
                "matched_movies": 0,
                "movies": 3,
                "deferred_series": 1,
                "deferred_movies": 3,
            }
        )
        self.assertEqual(result["state"], "failed")
        self.assertIn("Bazarr sync incomplete", result["message"])
        self.assertIn("deferred 1 series", result["message"])
        self.assertIn("deferred 3 movies", result["message"])
        self.assertIn("server logs", result["error"])

    def test_unconfigured_service_is_reported_as_skipped(self):
        result = self.run_sync({"skipped": True})
        self.assertEqual(result["state"], "completed")
        self.assertEqual(result["message"], "Bazarr is not configured")
        self.assertIsNone(result["error"])
