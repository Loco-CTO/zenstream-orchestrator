import unittest
from unittest.mock import MagicMock, patch

from app import bazarr
from app.bazarr import (
    BazarrClient,
    BazarrError,
    BazarrMatchError,
    BazarrSubtitleService,
)


class BazarrFreshLookupTest(unittest.TestCase):
    def setUp(self):
        bazarr._bazarr_source_health.clear()
        self.client = BazarrClient(
            {
                "address": "example.invalid",
                "port": 6767,
                "baseUrl": "",
                "useSsl": False,
                "apiKey": "test",
            }
        )
        self.addCleanup(self.client.close)

    def test_targeted_movie_and_episode_lookups_bypass_inventory_cache(self):
        with patch.object(
            self.client,
            "request",
            side_effect=[
                {"data": [{"radarrId": 42, "profileId": 1}]},
                {"data": [{"sonarrEpisodeId": 7, "sonarrSeriesId": 9}]},
                {"data": [{"sonarrSeriesId": 9, "profileId": 2}]},
                [{"profileId": 1, "items": []}],
            ],
        ) as request:
            self.assertEqual(self.client.fresh_movie(42)["profileId"], 1)
            self.assertNotIn("profileId", self.client.fresh_episode(7))
            self.assertEqual(self.client.fresh_series(9)["profileId"], 2)
            self.assertEqual(self.client.language_profiles()[0]["profileId"], 1)
        self.assertEqual(
            request.call_args_list[0].kwargs["params"], [("radarrid[]", "42")]
        )
        self.assertEqual(
            request.call_args_list[1].kwargs["params"], [("episodeid[]", "7")]
        )
        self.assertEqual(
            request.call_args_list[2].kwargs["params"], [("seriesid[]", "9")]
        )

    def test_missing_mismatched_or_ambiguous_target_fails_closed(self):
        for response in (
            {"data": []},
            {"data": [{"radarrId": 43}]},
            {"data": [{"radarrId": 42}, {"radarrId": 42}]},
        ):
            with (
                self.subTest(response=response),
                patch.object(self.client, "request", return_value=response),
                self.assertRaises(BazarrError),
            ):
                self.client.fresh_movie(42)

    def test_fresh_record_must_match_source_path_and_series(self):
        service = BazarrSubtitleService.__new__(BazarrSubtitleService)
        target = MagicMock()
        target.bazarr_root_path = "/tv"
        target.target_path = "/tv/show/episode.mkv"
        target.media_type = "episode"
        target.season_number = 1
        target.episode_number = 2
        resolution = {"seriesId": 9, "episodeId": 7}
        record = {
            "path": target.target_path,
            "sonarrSeriesId": 9,
            "sonarrEpisodeId": 7,
            "season": 1,
            "episode": 2,
        }
        client = MagicMock()
        client.fresh_episode.return_value = record
        self.assertEqual(
            service._fresh_matched_media(target, resolution, client)["sonarrEpisodeId"],
            7,
        )
        for change in (
            {"path": "/tv/other.mkv"},
            {"sonarrSeriesId": 10},
            {"sonarrSeriesId": None},
            {"episode": 3},
        ):
            client.fresh_episode.return_value = record | change
            with self.subTest(change=change), self.assertRaises(BazarrMatchError):
                service._fresh_matched_media(target, resolution, client)

    def test_episode_probe_uses_stock_series_profile_without_episode_profile_id(self):
        service = BazarrSubtitleService.__new__(BazarrSubtitleService)
        target = MagicMock()
        target.media_type = "episode"
        target.bazarr_root_path = "/tv"
        target.series_relative_path = "show"
        target.series_provider_ids = (("tvdb", "123"),)
        target.target_path = "/tv/show/episode.mkv"
        target.season_number, target.episode_number = 1, 2
        resolution = {"seriesId": 9, "episodeId": 7}
        client = MagicMock()
        client.fresh_episode.return_value = {
            "path": "/tv/show/episode.mkv",
            "sonarrSeriesId": 9,
            "sonarrEpisodeId": 7,
            "season": 1,
            "episode": 2,
        }
        client.fresh_series.return_value = {
            "path": "/tv/show",
            "sonarrSeriesId": 9,
            "tvdbId": 123,
            "profileId": 3,
        }
        client.language_profiles.return_value = [
            {"profileId": 3, "name": "Japanese", "items": [{"language": "ja"}]}
        ]
        client.request.return_value = {"data": []}
        entry = {"pending": True, "available": False}
        bazarr._bazarr_source_health[("stock",)] = entry
        with (
            patch("app.bazarr.BazarrClient", return_value=client),
            patch("app.bazarr._bazarr_source_slots"),
        ):
            service._probe_source({}, target, resolution, ("stock",), entry)
        self.assertTrue(entry["available"])
        client.fresh_series.assert_called_once_with(9)
        client.fresh_episode.assert_called_once_with(7)
        for change in ({"path": "/tv/other"}, {"tvdbId": 456}, {"profileId": None}):
            client.fresh_series.return_value = {
                "path": "/tv/show",
                "sonarrSeriesId": 9,
                "tvdbId": 123,
                "profileId": 3,
            } | change
            entry = {"pending": True, "available": False}
            bazarr._bazarr_source_health[("stock",)] = entry
            with (
                self.subTest(change=change),
                patch("app.bazarr.BazarrClient", return_value=client),
                patch("app.bazarr._bazarr_source_slots"),
            ):
                service._probe_source({}, target, resolution, ("stock",), entry)
            self.assertFalse(entry["available"])

    def test_profile_is_selected_only_from_fresh_matched_record(self):
        service = BazarrSubtitleService.__new__(BazarrSubtitleService)
        client = MagicMock()
        client.language_profiles.return_value = [
            {"profileId": 1, "items": [{"language": "en"}]},
            {"profileId": 2, "items": [{"language": "ja"}]},
        ]
        self.assertEqual(
            service._fresh_media_profile({"profileId": 2}, client)["items"][0][
                "language"
            ],
            "ja",
        )
        for bad in ({}, {"profileId": 3}):
            with self.subTest(bad=bad), self.assertRaises(BazarrMatchError):
                service._fresh_media_profile(bad, client)
        client.language_profiles.return_value.append({"profileId": 2, "items": []})
        with self.assertRaises(BazarrMatchError):
            service._fresh_media_profile({"profileId": 2}, client)

    def test_enhanced_profile_get_uses_flattened_items_with_groups(self):
        service = BazarrSubtitleService.__new__(BazarrSubtitleService)
        client = MagicMock()
        item = {"id": 1, "language": "ja", "forced": "False", "hi": "False"}
        client.language_profiles.return_value = [
            {
                "profileId": 4,
                "profileType": "enhanced",
                "items": [item],
                "groups": [{"id": 9, "items": [item]}],
            }
        ]
        self.assertEqual(
            service._fresh_media_profile({"profileId": 4}, client)["items"], [item]
        )
        client.language_profiles.return_value[0]["items"] = {"groups": []}
        with self.assertRaises(BazarrMatchError):
            service._fresh_media_profile({"profileId": 4}, client)

    def test_source_check_is_background_deduplicated_and_bounded(self):
        service = BazarrSubtitleService.__new__(BazarrSubtitleService)
        target = MagicMock()
        for field, value in {
            "media_file_id": "file",
            "target_path": "/media/film",
            "size": 10,
            "modified_ns": 20,
            "quick_fingerprint": "fingerprint",
            "media_type": "movie",
        }.items():
            setattr(target, field, value)
        connection = {"address": "example.invalid", "apiKey": "test"}
        with (
            patch("app.bazarr.threading.Thread") as thread,
            patch("app.bazarr._bazarr_source_slots") as slots,
        ):
            slots.acquire.return_value = True
            self.assertFalse(
                service._source_available(connection, target, {"movieId": 42})
            )
            self.assertFalse(
                service._source_available(connection, target, {"movieId": 42})
            )
            self.assertEqual(thread.call_count, 1)
            slots.acquire.assert_called_once_with(blocking=False)

    def test_source_probe_blocks_relevant_issues_but_not_unrelated_warnings(self):
        service = BazarrSubtitleService.__new__(BazarrSubtitleService)
        target = MagicMock()
        target.target_path = "/media/film/film.mkv"
        client = MagicMock()
        profile = {"name": "Japanese", "items": [{"language": "ja"}]}
        client.language_profiles.return_value = [profile, {"name": "English"}]
        for issues, expected in [
            ([{"object": "Host name checking disabled", "issue": "warning"}], True),
            ([{"object": "English", "issue": "warning"}], True),
            ([{"object": "/other", "issue": "warning"}], True),
            ([{"object": "/media", "issue": "unavailable"}], False),
            ([{"object": "Japanese", "issue": "invalid"}], False),
            ([{"object": "unknown", "issue": "unknown"}], False),
            ([{"object": "Japanese"}], False),
            ([{"issue": "missing object"}], False),
        ]:
            entry = {"pending": True, "available": False}
            bazarr._bazarr_source_health[("key",)] = entry
            client.request.return_value = {"data": issues}
            with (
                self.subTest(issues=issues),
                patch("app.bazarr.BazarrClient", return_value=client),
                patch.object(service, "_fresh_matched_media", return_value={}),
                patch.object(service, "_fresh_media_profile", return_value=profile),
                patch("app.bazarr._bazarr_source_slots"),
            ):
                service._probe_source({}, target, {}, ("key",), entry)
            self.assertEqual(entry["available"], expected)
