import hashlib
import json
import unittest
from unittest.mock import MagicMock, patch

from app import bazarr
from app.bazarr import BazarrSubtitleService


class BazarrHealthStatusTest(unittest.TestCase):
    def setUp(self):
        self.service = BazarrSubtitleService.__new__(BazarrSubtitleService)
        self.service.store = MagicMock()
        self.connection = {"address": "fixture", "port": 6767}
        self.service.store.internal.return_value = self.connection
        self.target = MagicMock()
        self.target.bazarr_root_path = "/media"
        self.target.media_file_id = "media"
        self.target.target_path = "/media/movie.mp4"
        self.target.size = 1
        self.target.modified_ns = 2
        self.target.quick_fingerprint = "fingerprint"
        self.target.media_type = "movie"
        self.enterContext(patch.object(bazarr, "_target", return_value=self.target))
        self.enterContext(
            patch.object(
                bazarr,
                "_target_status",
                side_effect=lambda target, resolution, state, *args: {"state": state},
            )
        )

    def test_global_pending_is_checking_but_failed_is_unavailable(self):
        identity = hashlib.sha256(
            json.dumps(self.connection, sort_keys=True, separators=(",", ":")).encode()
        ).digest()
        with (
            patch.object(bazarr, "_bazarr_health_available", return_value=False),
            patch.dict(
                bazarr._bazarr_health_state,
                {"identity": identity, "pending": True, "available": False},
                clear=True,
            ),
        ):
            self.assertEqual(
                self.service.status("user", "item", "source")["state"], "checking"
            )
            bazarr._bazarr_health_state["pending"] = False
            self.assertEqual(
                self.service.status("user", "item", "source")["state"], "unavailable"
            )

    def test_source_pending_is_checking_and_failed_is_unavailable(self):
        resolution = {"movieId": 42}
        key = self.service._source_health_key(self.connection, self.target, resolution)
        with (
            patch.object(bazarr, "_bazarr_health_available", return_value=True),
            patch.object(bazarr, "_find_mapped_target", return_value=resolution),
            patch.object(self.service, "_source_available", return_value=False),
            patch.dict(
                bazarr._bazarr_source_health,
                {key: {"pending": True, "available": False}},
                clear=True,
            ),
        ):
            self.assertEqual(
                self.service.status("user", "item", "source")["state"], "checking"
            )
            bazarr._bazarr_source_health[key]["pending"] = False
            self.assertEqual(
                self.service.status("user", "item", "source")["state"], "unavailable"
            )
