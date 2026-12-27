from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

_ORCHESTRATOR_ROOT = str(Path(__file__).resolve().parents[1])
if _ORCHESTRATOR_ROOT not in sys.path:
    sys.path.insert(0, _ORCHESTRATOR_ROOT)

from api.zenstream.openapi import (
    DOCUMENTATION_EXCLUDED_PATHS,
    NO_REQUEST_BODY_ROUTES,
    OPENAPI_TAGS,
    REALTIME_CHANNELS,
    _iter_api_routes,
)
from app.app import app

HTTP_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def _operations(schema: dict):
    return [
        (path, method.upper(), operation)
        for path, path_item in schema["paths"].items()
        for method, operation in path_item.items()
        if method.upper() in HTTP_METHODS
    ]


def _walk(value):
    yield value
    if isinstance(value, dict):
        for child in value.values():
            yield from _walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk(child)


def _examples(value):
    if isinstance(value, dict):
        for key, child in value.items():
            if key in {"example", "examples"}:
                yield from _walk(child)
            else:
                yield from _examples(child)
    elif isinstance(value, list):
        for child in value:
            yield from _examples(child)


class OpenApiContractTest(unittest.TestCase):
    def test_subtitle_upload_documents_multipart_and_queued_status(self):
        path = "/api/catalog/items/{entity_id}/bazarr/upload"
        upload = self.schema["paths"][path]["post"]
        schema = upload["requestBody"]["content"]["multipart/form-data"]["schema"]
        self.assertTrue(upload["requestBody"]["required"])
        self.assertEqual(
            set(schema["required"]), {"sourceId", "language", "forced", "hi", "file"}
        )
        self.assertEqual(schema["properties"]["file"]["format"], "binary")
        self.assertIn("202", upload["responses"])
        self.assertIn("409", upload["responses"])
        collision = upload["responses"]["409"]["content"]["application/json"]["example"]
        self.assertEqual(collision["detail"]["code"], "SUBTITLE_EXISTS")
        status = self.schema["paths"][path + "/status"]["get"]
        self.assertTrue(
            any(p["name"] == "sourceId" and p["required"] for p in status["parameters"])
        )

    def test_offline_discovery_is_authenticated_and_typed(self):
        operation = self.schema["paths"]["/api/offline/capabilities"]["get"]
        self.assertTrue(operation["security"])
        self.assertEqual(
            operation["responses"]["200"]["content"]["application/json"]["schema"][
                "$ref"
            ],
            "#/components/schemas/OfflineCapabilities",
        )

    @classmethod
    def setUpClass(cls):
        app.openapi_schema = None
        cls.schema = app.openapi()
        cls.operations = _operations(cls.schema)

    def test_curated_tags_are_ordered_and_every_operation_is_tagged(self):
        self.assertEqual(
            [tag["name"] for tag in self.schema["tags"]],
            [tag["name"] for tag in OPENAPI_TAGS],
        )
        self.assertNotIn("default", {tag["name"] for tag in self.schema["tags"]})
        for path, method, operation in self.operations:
            self.assertEqual(len(operation.get("tags", [])), 1, (method, path))
            self.assertIn(operation["tags"][0], {tag["name"] for tag in OPENAPI_TAGS})
            self.assertNotIn("default", operation["tags"])

    def test_documented_routes_match_api_routes_and_static_allowlist(self):
        expected = set()
        for route in _iter_api_routes(app):
            if not route.include_in_schema:
                continue
            expected.update(
                (method, route.path)
                for method in (route.methods or set())
                if method in HTTP_METHODS
            )
        actual = {(method, path) for path, method, _ in self.operations}
        self.assertEqual(actual, expected)
        for path in DOCUMENTATION_EXCLUDED_PATHS:
            self.assertNotIn(path, self.schema["paths"])

    def test_refresh_attempt_id_is_documented_as_optional_uuid(self):
        """Verify refresh documents its optional UUID request identifier."""
        operation = self.schema["paths"]["/api/auth/refresh"]["post"]
        request_schema = operation["requestBody"]["content"]["application/json"][
            "schema"
        ]
        schema_name = request_schema["$ref"].rsplit("/", 1)[-1]
        refresh_properties = self.schema["components"]["schemas"][schema_name][
            "properties"
        ]
        self.assertEqual(refresh_properties["refreshAttemptId"]["format"], "uuid")
        self.assertNotIn(
            "refreshAttemptId",
            self.schema["components"]["schemas"][schema_name].get("required", []),
        )

    def test_playlist_paging_membership_and_anchor_move_are_documented(self):
        """Verify playlist reads document membership and paging behavior."""
        owned = self.schema["paths"]["/api/account/playlists/{playlist_id}"]["get"]
        shared = self.schema["paths"]["/api/shared/playlists/{share_token}"]["get"]
        for operation in (owned, shared):
            names = {parameter["name"] for parameter in operation["parameters"]}
            self.assertTrue({"page", "pageSize"}.issubset(names))
        list_names = {
            parameter["name"]
            for parameter in self.schema["paths"]["/api/account/playlists"]["get"][
                "parameters"
            ]
        }
        self.assertIn("membershipSourceId", list_names)
        detail = self.schema["components"]["schemas"]["PlaylistDetail"]["properties"]
        self.assertTrue({"page", "pageSize", "hasMore", "isMember"}.issubset(detail))
        self.assertIn(
            "delete",
            self.schema["paths"][
                "/api/account/playlists/{playlist_id}/items/by-source/{source_id}"
            ],
        )
        self.assertIn(
            "patch",
            self.schema["paths"][
                "/api/account/playlists/{playlist_id}/items/{entry_id}/move"
            ],
        )

    def test_catalog_item_schema_documents_the_live_client_payload_shape(self):
        """Match catalog item response fields to the live client payload."""
        schemas = self.schema["components"]["schemas"]
        item_response = self.schema["paths"]["/api/catalog/items/{entity_id}"]["get"][
            "responses"
        ]["200"]["content"]["application/json"]["schema"]
        self.assertEqual(item_response["$ref"], "#/components/schemas/CatalogItem")
        item = schemas["CatalogItem"]["properties"]
        self.assertTrue(
            {
                "id",
                "type",
                "name",
                "libraryId",
                "metadata",
                "userState",
                "childIds",
                "seriesPrimaryImage",
                "albumId",
                "artistId",
            }.issubset(item)
        )
        self.assertEqual(
            item["userState"]["anyOf"][0]["$ref"],
            "#/components/schemas/CatalogUserState",
        )
        metadata_ref = item["metadata"]["anyOf"][0]["$ref"]
        metadata = schemas[metadata_ref.rsplit("/", 1)[-1]]["properties"]
        self.assertTrue(
            {"images", "credits", "artists", "contributingArtists"}.issubset(metadata)
        )

    def test_audio_play_start_documents_the_required_idempotency_key(self):
        """Match the audio play-start request contract to the live clients."""
        operation = self.schema["paths"]["/api/catalog/items/{entity_id}/play-start"][
            "post"
        ]
        request = operation["requestBody"]["content"]["application/json"]["schema"]
        self.assertEqual(request["$ref"], "#/components/schemas/PlayStartRequest")

        play_start = self.schema["components"]["schemas"]["PlayStartRequest"]
        self.assertEqual(play_start["required"], ["playbackInstanceId"])
        self.assertEqual(
            play_start["properties"]["playbackInstanceId"]["type"], "string"
        )
        self.assertEqual(play_start["properties"]["playbackInstanceId"]["minLength"], 1)
        self.assertEqual(
            play_start["properties"]["playbackInstanceId"]["maxLength"], 200
        )

    def test_lumi_routes_document_user_scope_admin_boundary_and_chat_shapes(self):
        """Keep Lumi chat account-scoped and integration changes admin-only."""
        paths = self.schema["paths"]
        user_paths = (
            "/api/lumi/models",
            "/api/lumi/conversations",
            "/api/lumi/conversations/{conversation_id}",
            "/api/lumi/conversations/{conversation_id}/turns",
            "/api/lumi/conversations/{conversation_id}/turns/stream",
            "/api/lumi/conversations/{conversation_id}/choice",
            "/api/lumi/preferences/model",
        )
        admin_paths = (
            "/api/admin/lumi/status",
            "/api/admin/lumi/releases",
            "/api/admin/lumi/settings",
            "/api/admin/lumi/installation",
            "/api/admin/lumi/models",
            "/api/admin/lumi/models/settings",
            "/api/admin/lumi/models/{model_id}",
            "/api/admin/lumi/models/{model_id}/download",
            "/api/admin/lumi/models/{model_id}/cancel",
        )

        for path in user_paths:
            operation = next(iter(paths[path].values()))
            self.assertEqual(operation["tags"], ["Lumi"], path)
            self.assertIn({"UserBearerAuth": []}, operation["security"], path)
        for path in admin_paths:
            operation = next(iter(paths[path].values()))
            self.assertEqual(operation["tags"], ["Admin · Lumi"], path)
            self.assertIn({"AdminSessionCookie": []}, operation["security"], path)

        schemas = self.schema["components"]["schemas"]
        turns = paths["/api/lumi/conversations/{conversation_id}/turns"]["post"]
        body_ref = turns["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        self.assertEqual(body_ref, "#/components/schemas/LumiTurnRequest")
        self.assertTrue(
            {"message", "model", "thinking"}.issubset(
                schemas["LumiTurnRequest"]["properties"]
            )
        )
        answer = schemas["LumiAnswer"]["properties"]
        self.assertTrue({"markdown", "references", "sources"}.issubset(answer))
        self.assertEqual(
            answer["references"]["items"]["$ref"],
            "#/components/schemas/LumiEntityReference",
        )
        self.assertEqual(
            answer["sources"]["items"]["$ref"],
            "#/components/schemas/LumiSource",
        )
        rename = paths["/api/lumi/conversations/{conversation_id}"]["patch"]
        rename_request = rename["requestBody"]["content"]["application/json"]["schema"]
        self.assertEqual(
            rename_request["$ref"],
            "#/components/schemas/LumiConversationRenameRequest",
        )
        self.assertIn({"UserBearerAuth": []}, rename["security"])
        delete = paths["/api/lumi/conversations/{conversation_id}"]["delete"]
        self.assertIn({"UserBearerAuth": []}, delete["security"])
        delete_response = delete["responses"]["200"]["content"]["application/json"][
            "schema"
        ]
        self.assertEqual(
            delete_response["$ref"],
            "#/components/schemas/LumiConversationDeleteResponse",
        )
        runtime_settings = paths["/api/admin/lumi/models/settings"]["patch"]
        self.assertEqual(
            runtime_settings["requestBody"]["content"]["application/json"]["schema"][
                "$ref"
            ],
            "#/components/schemas/LumiRuntimeSettingsRequest",
        )
        self.assertNotIn(
            "/api/lumi/playback",
            paths,
            "Lumi must not expose a playback action route.",
        )

    def test_syncplay_group_schema_documents_the_live_websocket_payload(self):
        """Keep the SyncPlay group schema aligned with its wire payload."""
        schemas = self.schema["components"]["schemas"]
        group = schemas["SyncplayGroup"]["properties"]
        self.assertTrue(
            {
                "id",
                "name",
                "hostUserId",
                "hostName",
                "allowViewerControls",
                "itemId",
                "position",
                "playing",
                "resumeWhenReady",
                "revision",
                "timelineRevision",
                "mediaGeneration",
                "anchorPosition",
                "anchorServerTime",
                "updatedAt",
            }.issubset(group)
        )
        member_ref = group["members"]["items"]["$ref"]
        member = schemas[member_ref.rsplit("/", 1)[-1]]["properties"]
        self.assertTrue({"role", "readyGeneration"}.issubset(member))

    def test_shared_client_response_schemas_match_live_payload_names(self):
        """Verify shared responses retain the field names clients consume."""
        schemas = self.schema["components"]["schemas"]
        notifications = schemas["NotificationPage"]["properties"]
        self.assertTrue({"items", "unreadCount", "nextCursor"}.issubset(notifications))
        notification = schemas["Notification"]["properties"]
        self.assertTrue(
            {
                "kind",
                "title",
                "subtitle",
                "itemId",
                "seriesId",
                "artistId",
                "readAt",
                "navigationTarget",
                "thumbnail",
            }.issubset(notification)
        )

        calendar_event = schemas["CalendarEvent"]["properties"]
        self.assertTrue(
            {
                "provider",
                "libraryName",
                "kind",
                "releaseType",
                "eventAt",
                "eventDate",
                "allDay",
                "monitored",
                "state",
                "seriesTitle",
                "catalogItemId",
                "catalogSeriesId",
                "metadataStatus",
                "followAvailable",
            }.issubset(calendar_event)
        )

        calendar_settings = schemas["CalendarSettings"]["properties"]
        self.assertEqual(set(calendar_settings), {"sonarr", "radarr"})
        connection_status = schemas["SonarrCalendarConnectionStatus"]["properties"]
        self.assertIn("apiVersion", connection_status)
        self.assertEqual(connection_status["apiVersion"]["enum"], ["v3", "v5"])
        radarr_status = schemas["RadarrCalendarConnectionStatus"]["properties"]
        self.assertEqual(radarr_status["apiVersion"]["const"], "v3")
        connection_update = schemas["SonarrCalendarConnectionUpdate"]["properties"]
        self.assertIn(
            ["v3", "v5"],
            [
                value.get("enum")
                for value in connection_update["apiVersion"].get("anyOf", [])
            ],
        )
        radarr_update = schemas["RadarrCalendarConnectionUpdate"]["properties"]
        self.assertIn(
            "v3",
            [
                value.get("const")
                for value in radarr_update["apiVersion"].get("anyOf", [])
            ],
        )
        calendar_settings_update = schemas["CalendarSettingsUpdate"]["properties"]
        self.assertTrue(
            {"enabled", "connections", "sonarr", "radarr"}.issubset(
                calendar_settings_update
            )
        )

        lyrics = schemas["LyricsResponse"]["properties"]
        self.assertIn("trackId", lyrics)
        lyrics_schema = lyrics["lyrics"]
        content_schemas = [
            value for value in lyrics_schema["anyOf"] if value.get("$ref")
        ]
        self.assertEqual(len(content_schemas), 1)
        content_schema = content_schemas[0]
        lyrics_content = schemas[content_schema["$ref"].rsplit("/", 1)[-1]][
            "properties"
        ]
        self.assertTrue(
            {"source", "timed", "language", "lines"}.issubset(lyrics_content)
        )

    def test_operation_ids_are_explicit_stable_and_unique(self):
        """Require explicit, stable, unique operation identifiers."""
        operation_ids = [
            operation["operationId"] for _, _, operation in self.operations
        ]
        self.assertEqual(len(operation_ids), len(set(operation_ids)))
        for path, method, operation in self.operations:
            self.assertRegex(
                operation["operationId"], rf"^{method.lower()}_[a-z0-9_]+$"
            )
            self.assertTrue(operation.get("summary"), (method, path))
            self.assertTrue(operation.get("description"), (method, path))

    def test_library_patch_documents_name_only_updates(self):
        """Allow an admin client to document a partial library rename."""
        operation = self.schema["paths"]["/api/admin/libraries/{library_id}"]["patch"]
        body_schema = operation["requestBody"]["content"]["application/json"]["schema"]
        self.assertEqual(
            body_schema["$ref"],
            "#/components/schemas/LibraryUpdateRequest",
        )
        update_schema = self.schema["components"]["schemas"]["LibraryUpdateRequest"]
        self.assertEqual(update_schema.get("required", []), [])
        self.assertIn("name", update_schema["properties"])
        self.assertIn("type", update_schema["properties"])
        self.assertIn("enabled", update_schema["properties"])

    def test_readiness_is_public_and_documents_database_failure(self):
        """Document public readiness and database-failure responses."""
        operation = self.schema["paths"]["/health/ready"]["get"]

        self.assertEqual(operation["summary"], "Check database readiness")
        self.assertEqual(operation["security"], [])
        self.assertIn("200", operation["responses"])
        self.assertIn("503", operation["responses"])
        error_schema = operation["responses"]["503"]["content"]["application/json"][
            "schema"
        ]
        self.assertEqual(error_schema["$ref"], "#/components/schemas/ErrorResponse")

    def test_write_operations_have_documented_request_bodies(self):
        """Require request-body schemas for documented write operations."""
        for path, method, operation in self.operations:
            if method not in {"POST", "PUT", "PATCH", "DELETE"}:
                continue
            if (method, path) in NO_REQUEST_BODY_ROUTES:
                continue
            self.assertIn("requestBody", operation, (method, path))
            content = operation["requestBody"].get("content", {})
            self.assertTrue(content, (method, path))
            for media_type, value in content.items():
                self.assertIn("schema", value, (method, path, media_type))

    def test_schema_references_resolve(self):
        """Ensure every schema reference used by the contract resolves."""
        schemas = self.schema["components"]["schemas"]
        for value in _walk(self.schema):
            if not isinstance(value, dict) or "$ref" not in value:
                continue
            reference = value["$ref"]
            self.assertTrue(reference.startswith("#/components/schemas/"), reference)
            self.assertIn(reference.rsplit("/", 1)[-1], schemas, reference)

    def test_json_responses_have_reusable_schemas_or_explicit_empty_status(self):
        """Require reusable schemas or explicit empty JSON response statuses."""
        for path, method, operation in self.operations:
            for status, response in operation["responses"].items():
                if status == "204":
                    self.assertNotIn("content", response, (method, path, status))
                    continue
                for media_type, content in response.get("content", {}).items():
                    if media_type != "application/json":
                        continue
                    self.assertIn("schema", content, (method, path, status))
                    schema = content["schema"]
                    if "$ref" in schema:
                        self.assertIn(
                            schema["$ref"].rsplit("/", 1)[-1],
                            self.schema["components"]["schemas"],
                        )
                    else:
                        self.assertTrue(
                            schema.get("type") or schema.get("oneOf"),
                            (method, path, status),
                        )

    def test_auth_schemes_and_realtime_guidance_are_present(self):
        """Document authentication schemes and realtime connection guidance."""
        schemes = self.schema["components"]["securitySchemes"]
        for name in (
            "UserBearerAuth",
            "UserSessionCookie",
            "ResourceTicket",
            "ArtworkTicket",
            "SocketTicket",
            "AdminSessionCookie",
        ):
            self.assertIn(name, schemes)
        for retired in ("AdminTokenHeader", "AdminUsernameHeader"):
            self.assertNotIn(retired, schemes)
        self.assertEqual(
            schemes["AdminSessionCookie"]["name"], schemes["UserSessionCookie"]["name"]
        )
        self.assertEqual(
            self.schema["paths"]["/api/auth/login"]["post"]["security"], []
        )
        self.assertTrue(
            any(
                "UserBearerAuth" in requirement
                for requirement in self.schema["paths"]["/api/catalog/items"]["get"][
                    "security"
                ]
            )
        )
        self.assertIn(
            "ResourceTicket",
            self.schema["paths"]["/api/playback/items/{entity_id}/stream"]["get"][
                "security"
            ][-1],
        )
        self.assertEqual(
            self.schema["paths"]["/api/admin/libraries"]["get"]["security"],
            [{"AdminSessionCookie": []}],
        )
        self.assertEqual(
            set(self.schema["x-zenstream-websockets"]), set(REALTIME_CHANNELS)
        )
        self.assertIn("/api/ws/catalog", self.schema["info"]["description"])
        self.assertIn("/api/ws/syncplay", self.schema["info"]["description"])

    def test_media_contracts_and_pending_headers_are_documented(self):
        """Document media response statuses and pending-resource headers."""
        stream = self.schema["paths"]["/api/playback/items/{entity_id}/stream"]
        self.assertIn("206", stream["get"]["responses"])
        self.assertIn("416", stream["get"]["responses"])
        self.assertIn("Accept-Ranges", stream["get"]["responses"]["206"]["headers"])
        self.assertIn("Content-Range", stream["get"]["responses"]["416"]["headers"])
        self.assertIn(
            "application/vnd.apple.mpegurl",
            self.schema["paths"]["/api/playback/sessions/{session_id}/{filename}"][
                "get"
            ]["responses"]["200"]["content"],
        )
        self.assertIn(
            "video/mp2t",
            self.schema["paths"]["/api/playback/sessions/{session_id}/{filename}"][
                "get"
            ]["responses"]["200"]["content"],
        )
        self.assertIn(
            "text/vtt",
            self.schema["paths"][
                "/api/playback/items/{entity_id}/subtitles/{media_file_id}.vtt"
            ]["get"]["responses"]["200"]["content"],
        )
        image = self.schema["paths"][
            "/api/catalog/items/{entity_id}/images/{image_type}"
        ]["get"]["responses"]
        self.assertIn("202", image)
        self.assertIn("Retry-After", image["202"]["headers"])
        self.assertIn("X-ZenStream-Image-State", image["202"]["headers"])
        image_parameters = {
            parameter["name"]: parameter
            for parameter in self.schema["paths"][
                "/api/catalog/items/{entity_id}/images/{image_type}"
            ]["get"]["parameters"]
        }
        self.assertEqual(image_parameters["w"]["schema"]["enum"], [160, 320])
        self.assertNotIn("av", image_parameters)
        trickplay = self.schema["paths"]["/api/playback/items/{entity_id}/trickplay"][
            "get"
        ]["responses"]
        self.assertIn("Retry-After", trickplay["202"]["headers"])
        artwork_status = self.schema["paths"]["/api/admin/artwork-variants/status"][
            "get"
        ]
        self.assertIn(
            "AdminSessionCookie",
            artwork_status["security"][0],
        )
        status_schema = artwork_status["responses"]["200"]["content"][
            "application/json"
        ]["schema"]
        self.assertEqual(
            status_schema["$ref"],
            "#/components/schemas/ArtworkVariantStatus",
        )
        self.assertEqual(
            self.schema["components"]["schemas"]["ArtworkVariantStatus"]["properties"][
                "state"
            ]["enum"],
            ["starting", "warming", "ready", "degraded", "unavailable"],
        )

    def test_documented_success_statuses_match_known_mutations(self):
        """Match documented success statuses to known mutations."""
        no_content = (
            ("POST", "/api/account/password"),
            ("POST", "/api/auth/logout"),
            ("DELETE", "/api/account/watch-history"),
            ("POST", "/api/admin/logout"),
            ("DELETE", "/api/admin/users/{user_id}"),
            ("DELETE", "/api/admin/libraries/{library_id}"),
            ("DELETE", "/api/admin/invites/{invite_id}"),
            ("DELETE", "/api/syncplay/groups/{group_id}"),
        )
        for method, path in no_content:
            responses = self.schema["paths"][path][method.lower()]["responses"]
            self.assertIn("204", responses, (method, path))
            self.assertNotIn("200", responses, (method, path))
            self.assertNotIn("content", responses["204"], (method, path))

        created = (
            ("POST", "/api/user/register"),
            ("POST", "/api/admin/accounts"),
            ("POST", "/api/admin/invites"),
            ("POST", "/api/admin/users"),
            ("POST", "/api/admin/libraries"),
            ("POST", "/api/syncplay/groups"),
        )
        for method, path in created:
            self.assertIn(
                "201", self.schema["paths"][path][method.lower()]["responses"]
            )

        accepted = (
            ("POST", "/api/admin/libraries/{library_id}/scan"),
            ("POST", "/api/admin/jobs/{job_id}/run"),
        )
        for method, path in accepted:
            self.assertIn(
                "202", self.schema["paths"][path][method.lower()]["responses"]
            )

        self.assertIn(
            "audioLanguages",
            self.schema["components"]["schemas"]["PlaybackPreferences"]["properties"],
        )
        self.assertIn(
            "initialPage",
            self.schema["components"]["schemas"]["CatalogLibrariesResponse"][
                "properties"
            ],
        )

    def test_examples_are_synthetic_and_have_no_absolute_paths_or_real_secret_shapes(
        self,
    ):
        """Keep examples synthetic and free of local paths or secret shapes."""
        forbidden = (
            re.compile(r"(?<![A-Za-z])[A-Za-z]:[\\/]"),
            re.compile(r"(?:^|/)(?:Users|home|var|tmp)(?:/|$)", re.IGNORECASE),
            re.compile(r"(?:sk|ghp|AIza)[-_][A-Za-z0-9_-]{8,}"),
            re.compile(r"^eyJ[A-Za-z0-9_-]{20,}$"),
        )
        for value in _examples(self.schema):
            if not isinstance(value, str):
                continue
            for pattern in forbidden:
                self.assertIsNone(pattern.search(value), value)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
