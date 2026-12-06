import asyncio
import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from api.zenstream import application_routes as app_module
from fastapi import HTTPException
from starlette.requests import Request


def _request(
    method: str = "GET",
    *,
    cookie: str | None = None,
    bearer: str | None = None,
    participant: str | None = "browser-tab",
) -> Request:
    headers = [(b"host", b"example.test")]
    if cookie:
        headers.append(
            (b"cookie", f"__Host-zenstream-session={cookie}".encode("ascii"))
        )
    if bearer:
        headers.append((b"authorization", f"Bearer {bearer}".encode("ascii")))
    if participant:
        headers.append((b"x-zenstream-participant", participant.encode("ascii")))
    return Request(
        {
            "type": "http",
            "method": method,
            "scheme": "https",
            "path": "/api/syncplay/groups",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("example.test", 443),
        }
    )


class _HubWebSocket:
    def __init__(self):
        self.messages = []
        self.closed = []

    @staticmethod
    async def accept():
        return None

    async def send_json(self, payload):
        self.messages.append(payload)

    async def close(self, code=1000, reason=""):
        self.closed.append((code, reason))


class SyncplayWebSocketHubTest(unittest.TestCase):
    def test_replaces_duplicate_socket_for_same_participant(self):
        async def scenario():
            hub = app_module.WebSocketHub()
            old = _HubWebSocket()
            new = _HubWebSocket()
            await hub.connect(old, "user-1", "tab-1")
            await hub.connect(new, "user-1", "tab-1")
            await hub.broadcast(
                {"version": 1, "type": "group", "group": {"id": "group-1"}}
            )
            await asyncio.sleep(0)
            try:
                self.assertEqual(await hub.sockets_for("user-1", "tab-1"), (new,))
                self.assertEqual(old.messages, [])
                self.assertEqual(len(new.messages), 1)
                self.assertEqual(old.closed, [(1000, "Replaced")])
            finally:
                await hub.remove(new)

        asyncio.run(scenario())

    def test_keeps_different_participants_independent(self):
        async def scenario():
            hub = app_module.WebSocketHub()
            first = _HubWebSocket()
            second = _HubWebSocket()
            await hub.connect(first, "user-1", "tab-1")
            await hub.connect(second, "user-1", "tab-2")
            await hub.broadcast({"version": 1, "type": "group-ended", "id": "group-1"})
            await asyncio.sleep(0)
            try:
                self.assertEqual(len(first.messages), 1)
                self.assertEqual(len(second.messages), 1)
                self.assertEqual(await hub.sockets_for("user-1", "tab-1"), (first,))
                self.assertEqual(await hub.sockets_for("user-1", "tab-2"), (second,))
            finally:
                await hub.remove(first)
                await hub.remove(second)

        asyncio.run(scenario())


class SyncplayMediaSourceTest(unittest.TestCase):
    def test_only_an_unambiguous_video_source_is_bound_to_a_room(self):
        with patch.object(app_module, "OfflineAssets") as factory:
            assets = factory.return_value
            assets.db.read_execute.return_value = [("source", "h264")]
            assets.source.return_value = {"id": "source", "revision": "revision"}
            self.assertEqual(
                app_module._syncplay_media_source("user", "movie"),
                ("source", "revision"),
            )
            assets.source.assert_called_once_with("user", "movie", "source")

            for rows in ([], [("source", None)], [("source", "h264"), ("alt", "hevc")]):
                assets.source.reset_mock()
                assets.db.read_execute.return_value = rows
                self.assertEqual(
                    app_module._syncplay_media_source("user", "movie"), (None, None)
                )
                assets.source.assert_not_called()

            assets.db.read_execute.return_value = [("source", "h264")]
            assets.source.side_effect = FileNotFoundError
            self.assertEqual(
                app_module._syncplay_media_source("user", "movie"), (None, None)
            )


class SyncplayRouteAuthenticationTest(unittest.TestCase):
    def test_browser_cookie_can_list_groups(self):
        account_model = MagicMock()
        account_model.authenticate_token.return_value = {
            "id": "user-1",
            "username": "Viewer",
        }
        syncplay_model = MagicMock()
        syncplay_model.db.execute.return_value = []

        with (
            patch("app.client_auth.Account", return_value=account_model),
            patch.object(app_module, "SyncplayGroup", return_value=syncplay_model),
        ):
            result = asyncio.run(
                app_module.syncplay_groups(_request(cookie="browser-session"))
            )

        self.assertEqual(result, {"groups": []})
        account_model.authenticate_token.assert_called_once_with("browser-session")

    def test_browser_cookie_can_create_group(self):
        account_model = MagicMock()
        account_model.authenticate_token.return_value = {
            "id": "user-1",
            "username": "Viewer",
        }
        group = MagicMock()
        group.state.return_value = {"id": "group-1", "members": []}

        with (
            patch("app.client_auth.Account", return_value=account_model),
            patch.object(
                app_module.SyncplayGroup, "create", return_value=group
            ) as create,
            patch.object(app_module.hub, "broadcast", new=AsyncMock()) as broadcast,
        ):
            response = asyncio.run(
                app_module.syncplay_create(
                    _request(method="POST", cookie="browser-session")
                )
            )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(json.loads(response.body), {"id": "group-1", "members": []})
        create.assert_called_once_with("user-1", "browser-tab", "Viewer")
        broadcast.assert_awaited_once()

    def test_join_uses_authenticated_username_when_client_omits_username_header(self):
        account_model = MagicMock()
        account_model.authenticate_token.return_value = {
            "id": "user-1",
            "username": "anson",
        }
        cursor = MagicMock()
        cursor.fetchone.return_value = None
        cursor.fetchall.return_value = []
        state = {"id": "group-1", "revision": 0, "members": []}
        group = MagicMock()
        group.state.return_value = state

        def mutate(user, expected_revision, operation_id, apply):
            apply(cursor, state)
            return state

        group.mutate.side_effect = mutate

        async def run_control_inline(function, *args, **kwargs):
            if function is app_module.SyncplayGroup:
                return group
            return function(*args, **kwargs)

        with (
            patch("app.client_auth.Account", return_value=account_model),
            patch.object(app_module, "run_control", side_effect=run_control_inline),
            patch.object(app_module.hub, "broadcast", new=AsyncMock()) as broadcast,
        ):
            response = asyncio.run(
                app_module.syncplay_join(
                    "group-1", _request(method="POST", cookie="browser-session")
                )
            )

        self.assertIs(response, state)
        self.assertIn(
            (
                "UPDATE syncplay_members SET username=? WHERE group_id=? AND user_id=? AND participant_id=?",
                ("anson", "group-1", "user-1", "browser-tab"),
            ),
            [call.args for call in cursor.execute.call_args_list],
        )
        broadcast.assert_awaited_once()

    def test_bearer_client_remains_supported(self):
        account_model = MagicMock()
        account_model.authenticate_token.return_value = {
            "id": "user-1",
            "username": "Viewer",
        }
        syncplay_model = MagicMock()
        syncplay_model.db.execute.return_value = []

        with (
            patch("app.client_auth.Account", return_value=account_model),
            patch.object(app_module, "SyncplayGroup", return_value=syncplay_model),
        ):
            result = asyncio.run(
                app_module.syncplay_groups(_request(bearer="api-token"))
            )

        self.assertEqual(result, {"groups": []})
        account_model.authenticate_token.assert_called_once_with("api-token")

    def test_invalid_authentication_is_rejected(self):
        account_model = MagicMock()
        account_model.authenticate_token.return_value = None
        with (
            patch("app.client_auth.Account", return_value=account_model),
            self.assertRaises(HTTPException) as raised,
        ):
            app_module._sync_identity(_request(cookie="invalid-session"))
        self.assertEqual(raised.exception.status_code, 401)

    def test_missing_participant_is_rejected(self):
        account_model = MagicMock()
        account_model.authenticate_token.return_value = {
            "id": "user-1",
            "username": "Viewer",
        }
        with (
            patch("app.client_auth.Account", return_value=account_model),
            self.assertRaises(HTTPException) as raised,
        ):
            app_module._sync_identity(
                _request(cookie="browser-session", participant=None)
            )
        self.assertEqual(raised.exception.status_code, 401)


class SyncplayCommandRouteTest(unittest.TestCase):
    def test_stale_item_command_is_rejected_without_changing_readiness(self):
        state = {
            "id": "group-1",
            "hostUserId": "user-1",
            "allowViewerControls": False,
            "itemId": "episode-2",
            "revision": 8,
            "mediaGeneration": 2,
            "resumeWhenReady": True,
            "pauseReason": "readiness",
            "members": [
                {
                    "userId": "user-1",
                    "participantId": "browser-tab",
                    "viewing": True,
                    "loading": True,
                    "readyGeneration": -1,
                }
            ],
        }
        cursor = MagicMock()
        group = MagicMock()

        def mutate(user, expected_revision, operation_id, apply):
            apply(cursor, state)
            return state

        group.mutate.side_effect = mutate

        async def run_control_inline(function, *args, **kwargs):
            return function(*args, **kwargs)

        with (
            patch.object(
                app_module,
                "_sync_group_context",
                new=AsyncMock(
                    return_value=(
                        "user-1",
                        "browser-tab",
                        group,
                        {
                            "position": 0,
                            "action": "pause",
                            "itemId": "episode-1",
                            "playing": False,
                        },
                    )
                ),
            ),
            patch.object(
                app_module, "run_control", new=AsyncMock(side_effect=run_control_inline)
            ),
            patch.object(app_module.hub, "broadcast", new=AsyncMock()) as broadcast,
            self.assertRaises(HTTPException) as raised,
        ):
            asyncio.run(app_module.syncplay_command("group-1", _request("POST")))

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(raised.exception.detail["group"], state)
        self.assertEqual(state["itemId"], "episode-2")
        self.assertTrue(state["resumeWhenReady"])
        self.assertEqual(state["pauseReason"], "readiness")
        cursor.execute.assert_not_called()
        broadcast.assert_not_awaited()


class SyncplayPresenceRouteTest(unittest.TestCase):
    def test_pause_room_is_forwarded_as_a_boolean_presence_option(self):
        state = {"id": "group-1", "revision": 4, "members": []}
        cursor = MagicMock()
        group = MagicMock()

        def mutate(user, expected_revision, operation_id, apply):
            apply(cursor, state)
            return state

        group.mutate.side_effect = mutate

        async def run_control_inline(function, *args, **kwargs):
            return function(*args, **kwargs)

        with (
            patch.object(
                app_module,
                "_sync_group_context",
                new=AsyncMock(
                    return_value=(
                        "user-1",
                        "browser-tab",
                        group,
                        {
                            "mediaGeneration": 2,
                            "timelineRevision": 8,
                            "presenceSequence": 3,
                            "viewing": False,
                            "loading": False,
                            "pauseRoom": True,
                        },
                    )
                ),
            ),
            patch.object(
                app_module, "run_control", new=AsyncMock(side_effect=run_control_inline)
            ),
            patch.object(app_module.hub, "broadcast", new=AsyncMock()) as broadcast,
        ):
            response = asyncio.run(
                app_module.syncplay_presence("group-1", _request("POST"))
            )

        self.assertIs(response, state)
        group.apply_presence.assert_called_once_with(
            cursor,
            state,
            "user-1",
            "browser-tab",
            2,
            8,
            3,
            False,
            False,
            True,
        )
        broadcast.assert_awaited_once()

    def test_identical_presence_does_not_broadcast(self):
        state = {"id": "group-1", "revision": 4, "members": []}
        cursor = MagicMock()
        group = MagicMock()
        group.apply_presence.return_value = False

        def mutate(user, expected_revision, operation_id, apply):
            apply(cursor, state)
            return state

        group.mutate.side_effect = mutate

        async def run_control_inline(function, *args, **kwargs):
            return function(*args, **kwargs)

        with (
            patch.object(
                app_module,
                "_sync_group_context",
                new=AsyncMock(
                    return_value=(
                        "user-1",
                        "browser-tab",
                        group,
                        {
                            "mediaGeneration": 2,
                            "timelineRevision": 8,
                            "presenceSequence": 4,
                            "viewing": True,
                            "loading": False,
                        },
                    )
                ),
            ),
            patch.object(
                app_module, "run_control", new=AsyncMock(side_effect=run_control_inline)
            ),
            patch.object(app_module.hub, "broadcast", new=AsyncMock()) as broadcast,
        ):
            response = asyncio.run(
                app_module.syncplay_presence("group-1", _request("POST"))
            )

        self.assertIs(response, state)
        broadcast.assert_not_awaited()

    def test_pause_room_must_be_boolean(self):
        group = MagicMock()
        with (
            patch.object(
                app_module,
                "_sync_group_context",
                new=AsyncMock(
                    return_value=(
                        "user-1",
                        "browser-tab",
                        group,
                        {
                            "mediaGeneration": 2,
                            "timelineRevision": 8,
                            "presenceSequence": 3,
                            "pauseRoom": "true",
                        },
                    )
                ),
            ),
            self.assertRaises(HTTPException) as raised,
        ):
            asyncio.run(app_module.syncplay_presence("group-1", _request("POST")))

        self.assertEqual(raised.exception.status_code, 400)
        group.mutate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
