import unittest
from unittest.mock import patch

import httpx
from app.integration_test_connection import test_integration_connection


class IntegrationConnectionTest(unittest.TestCase):
    def setUp(self):
        self.values = {
            "address": "localhost",
            "port": 6767,
            "baseUrl": "",
            "useSsl": False,
            "apiKey": "test-key",
        }

    def test_bazarr_checks_authenticated_status(self):
        with patch("app.integration_test_connection.httpx.Client") as client:
            request = client.return_value.__enter__.return_value.get
            request.return_value = httpx.Response(
                200, json={"data": {"bazarr_version": "1.6.3"}}
            )
            result = test_integration_connection("bazarr", self.values)
        self.assertTrue(result["ok"])
        request.assert_called_once_with(
            "http://localhost:6767/api/system/status",
            headers={"X-Api-Key": "test-key", "Accept": "application/json"},
        )

    def test_arr_version_and_service_identity(self):
        with patch("app.integration_test_connection.httpx.Client") as client:
            request = client.return_value.__enter__.return_value.get
            request.return_value = httpx.Response(
                200, json={"appName": "Sonarr", "version": "5"}
            )
            result = test_integration_connection(
                "sonarr", {**self.values, "apiVersion": "v5"}
            )
        self.assertTrue(result["ok"])
        self.assertEqual(
            request.call_args.args[0], "http://localhost:6767/api/v5/system/status"
        )
        with patch("app.integration_test_connection.httpx.Client") as client:
            client.return_value.__enter__.return_value.get.return_value = (
                httpx.Response(200, json={"appName": "Sonarr", "version": "5"})
            )
            self.assertEqual(
                test_integration_connection("radarr", self.values)["code"], "response"
            )

    def test_authentication_and_network_errors_are_distinct(self):
        with patch("app.integration_test_connection.httpx.Client") as client:
            request = client.return_value.__enter__.return_value.get
            request.return_value = httpx.Response(401)
            self.assertEqual(
                test_integration_connection("bazarr", self.values)["code"],
                "authentication",
            )
            request.side_effect = httpx.ReadTimeout("timeout")
            self.assertEqual(
                test_integration_connection("bazarr", self.values)["code"], "timeout"
            )
            request.side_effect = httpx.ConnectError("connection refused")
            self.assertEqual(
                test_integration_connection("bazarr", self.values)["code"], "connection"
            )

    def test_saved_key_is_never_sent_to_a_changed_address(self):
        with (
            patch("app.integration_test_connection.BazarrConnectionStore") as store,
            patch("app.integration_test_connection.httpx.Client") as client,
        ):
            store.return_value.internal.return_value = {
                **self.values,
                "apiKey": "saved-key",
            }
            values = {**self.values, "address": "other.example", "apiKey": ""}
            with self.assertRaisesRegex(ValueError, "Enter the API key"):
                test_integration_connection("bazarr", values)
            client.assert_not_called()

    def test_saved_key_can_test_unchanged_connection(self):
        with (
            patch("app.integration_test_connection.BazarrConnectionStore") as store,
            patch("app.integration_test_connection.httpx.Client") as client,
        ):
            store.return_value.internal.return_value = {
                **self.values,
                "apiKey": "saved-key",
            }
            request = client.return_value.__enter__.return_value.get
            request.return_value = httpx.Response(
                200, json={"data": {"bazarr_version": "1"}}
            )
            self.assertTrue(
                test_integration_connection("bazarr", {**self.values, "apiKey": ""})[
                    "ok"
                ]
            )
            self.assertEqual(
                request.call_args.kwargs["headers"]["X-Api-Key"], "saved-key"
            )
