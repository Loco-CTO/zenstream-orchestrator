import unittest

import httpx
from app.bazarr import BazarrClient, BazarrError


class BazarrUploadTransportTest(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.status = 204

        def handle(request):
            self.requests.append(request)
            return httpx.Response(self.status)

        self.client = BazarrClient.__new__(BazarrClient)
        self.client.connection = {
            "address": "localhost",
            "port": 6767,
            "baseUrl": "",
            "useSsl": False,
        }
        self.client._http_client = httpx.Client(transport=httpx.MockTransport(handle))

    def tearDown(self):
        self.client.close()

    def test_movie_and_episode_use_stock_multipart_endpoints(self):
        self.client.upload_subtitle(
            "movie", {"movieId": 42}, "en", True, False, "safe.srt", b"subtitle"
        )
        self.client.upload_subtitle(
            "episode",
            {"seriesId": 7, "episodeId": 9},
            "ja",
            False,
            True,
            "other.srt",
            b"other",
        )
        movie, episode = self.requests
        self.assertEqual(movie.url.path, "/api/movies/subtitles")
        self.assertEqual(episode.url.path, "/api/episodes/subtitles")
        self.assertIn(b'name="radarrid"', movie.content)
        self.assertIn(b'name="seriesid"', episode.content)
        self.assertIn(b'name="episodeid"', episode.content)
        self.assertIn(b"subtitle", movie.content)

    def test_unexpected_response_is_not_accepted(self):
        self.status = 200
        with self.assertRaises(BazarrError):
            self.client.upload_subtitle(
                "movie", {"movieId": 1}, "en", False, False, "a.srt", b"data"
            )
