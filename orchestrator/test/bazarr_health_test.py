import unittest
from unittest.mock import MagicMock, patch

import httpx
from app import bazarr


class BazarrHealthTest(unittest.TestCase):
    def setUp(self):
        bazarr._bazarr_health_state.clear()
        self.connection = {
            "address": "example.invalid",
            "port": 6767,
            "useSsl": False,
            "baseUrl": "",
            "apiKey": "secret",
            "settingsRevision": "first",
            "mappings": {},
        }

    def test_pending_probe_is_deduplicated_and_credential_change_invalidates(self):
        with patch("app.bazarr.threading.Thread") as thread:
            self.assertFalse(bazarr._bazarr_health_available(self.connection))
            self.assertFalse(bazarr._bazarr_health_available(self.connection))
            self.assertEqual(thread.call_count, 1)
            generation = bazarr._bazarr_health_state["generation"]
            bazarr._bazarr_health_state["available"] = True
            self.assertFalse(
                bazarr._bazarr_health_available(
                    self.connection
                    | {"apiKey": "changed", "settingsRevision": "second"}
                )
            )
            self.assertEqual(thread.call_count, 2)
            self.assertIsNot(generation, bazarr._bazarr_health_state["generation"])

    def test_authenticated_probe_and_superseded_result(self):
        generation = object()
        bazarr._bazarr_health_state.update(generation=generation, available=False)
        response = MagicMock()
        response.json.return_value = {"data": {"bazarr_version": "1"}}
        client = MagicMock()
        client.__enter__.return_value.get.return_value = response
        with patch("app.bazarr.httpx.Client", return_value=client):
            bazarr._probe_bazarr_health(self.connection, generation)
            self.assertTrue(bazarr._bazarr_health_state["available"])
            client.__enter__.return_value.get.assert_called_once_with(
                "http://example.invalid:6767/api/system/status",
                headers={"X-Api-Key": "secret"},
            )
            bazarr._bazarr_health_state.update(generation=object(), available=False)
            bazarr._probe_bazarr_health(self.connection, generation)
            self.assertFalse(bazarr._bazarr_health_state["available"])

    def test_invalid_probe_payload_fails_closed(self):
        generation = object()
        bazarr._bazarr_health_state.update(generation=generation, available=True)
        response = MagicMock()
        response.json.return_value = {"status": "OK"}
        client = MagicMock()
        client.__enter__.return_value.get.return_value = response
        with patch("app.bazarr.httpx.Client", return_value=client):
            bazarr._probe_bazarr_health(self.connection, generation)
        self.assertFalse(bazarr._bazarr_health_state["available"])

    def test_bad_credentials_fail_closed_and_later_probe_recovers(self):
        generation = object()
        bazarr._bazarr_health_state.update(generation=generation, available=True)
        response = MagicMock()
        response.raise_for_status.side_effect = httpx.HTTPStatusError(
            "unauthorized",
            request=httpx.Request("GET", "http://example.invalid"),
            response=httpx.Response(401),
        )
        client = MagicMock()
        client.__enter__.return_value.get.return_value = response
        with patch("app.bazarr.httpx.Client", return_value=client):
            bazarr._probe_bazarr_health(self.connection, generation)
            self.assertFalse(bazarr._bazarr_health_state["available"])
            response.raise_for_status.side_effect = None
            response.json.return_value = {"data": {"bazarr_version": "1"}}
            bazarr._probe_bazarr_health(self.connection, generation)
        self.assertTrue(bazarr._bazarr_health_state["available"])

    def test_removing_configuration_invalidates_in_flight_health(self):
        generation = object()
        bazarr._bazarr_health_state.update(generation=generation, available=True)
        store = bazarr.BazarrConnectionStore.__new__(bazarr.BazarrConnectionStore)
        store.db = MagicMock()
        store.clear()
        self.assertEqual(bazarr._bazarr_health_state, {})
        response = MagicMock()
        response.json.return_value = {"data": {"bazarr_version": "1"}}
        client = MagicMock()
        client.__enter__.return_value.get.return_value = response
        with patch("app.bazarr.httpx.Client", return_value=client):
            bazarr._probe_bazarr_health(self.connection, generation)
        self.assertEqual(bazarr._bazarr_health_state, {})

    def test_unhealthy_service_blocks_operations(self):
        service = bazarr.BazarrSubtitleService.__new__(bazarr.BazarrSubtitleService)
        service.store = MagicMock()
        service.store.internal.return_value = self.connection
        target = MagicMock()
        target.bazarr_root_path = "/media"
        with (
            patch("app.bazarr._bazarr_health_available", return_value=False),
            self.assertRaises(bazarr.BazarrMatchError) as caught,
        ):
            service._client(target)
        self.assertEqual(caught.exception.code, "unavailable")

    def test_unhealthy_status_hides_mapped_source(self):
        service = bazarr.BazarrSubtitleService.__new__(bazarr.BazarrSubtitleService)
        service.store = MagicMock()
        service.store.internal.return_value = self.connection
        target = MagicMock()
        target.bazarr_root_path = "/media"
        target.local_subtitles = ()
        with (
            patch("app.bazarr._target", return_value=target),
            patch("app.bazarr._bazarr_health_available", return_value=False),
            patch("app.bazarr._find_mapped_target") as find_mapping,
        ):
            result = service.status("user", "entity", "source")
        self.assertEqual(result["state"], "unavailable")
        self.assertFalse(result["available"])
        find_mapping.assert_not_called()

    def test_unmapped_library_is_not_matched_even_if_health_is_good(self):
        service = bazarr.BazarrSubtitleService.__new__(bazarr.BazarrSubtitleService)
        service.store = MagicMock()
        service.store.internal.return_value = self.connection
        target = MagicMock()
        target.bazarr_root_path = None
        target.local_subtitles = ()
        with (
            patch("app.bazarr._target", return_value=target),
            patch("app.bazarr._find_mapped_target") as find_mapping,
            patch("app.bazarr._bazarr_health_available") as health,
        ):
            result = service.status("user", "entity", "source")
        self.assertEqual(result["state"], "not_configured")
        self.assertFalse(result["available"])
        find_mapping.assert_not_called()
        health.assert_not_called()

    def test_source_target_falls_back_to_library_directory(self):
        catalog = MagicMock()
        catalog.require_entity.return_value = (None, None, None, "movie")
        source = (
            "source",
            "file",
            "library",
            "/local",
            "film.mkv",
            1,
            2,
            None,
            None,
            None,
            None,
            None,
            "movie",
        )
        catalog.db.execute.side_effect = [[source], [], [], []]
        with patch("app.bazarr.Catalog", return_value=catalog):
            target = bazarr._target("user", "entity", "source")
        self.assertEqual(target.bazarr_root_path, "/local")
        self.assertEqual(target.target_path, "/local/film.mkv")
