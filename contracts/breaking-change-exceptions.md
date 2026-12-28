# Breaking change exceptions

The ten existing findings use oasdiff's `request-parameter-enum-value-removed` check and
correct the published contract without removing runtime-accepted inputs. Home
still accepts all five listed values; its enum moved into the string branch of
the nullable `anyOf`, which oasdiff reports as removals from the old top-level
enum. Item detail accepts only `header`, `episodes`, `similar`, and `credits`;
its old Home values were rejected by the handler. The correction documents
existing runtime behavior. Remove these entries after the corrected snapshot
has become the comparison base.

GET /api/catalog/home removed the enum value `continueWatching` from the `query` request parameter `section`
GET /api/catalog/home removed the enum value `derived` from the `query` request parameter `section`
GET /api/catalog/home removed the enum value `featured` from the `query` request parameter `section`
GET /api/catalog/home removed the enum value `library` from the `query` request parameter `section`
GET /api/catalog/home removed the enum value `nextUp` from the `query` request parameter `section`
GET /api/catalog/items/{entity_id}/detail removed the enum value `continueWatching` from the `query` request parameter `section`
GET /api/catalog/items/{entity_id}/detail removed the enum value `derived` from the `query` request parameter `section`
GET /api/catalog/items/{entity_id}/detail removed the enum value `featured` from the `query` request parameter `section`
GET /api/catalog/items/{entity_id}/detail removed the enum value `library` from the `query` request parameter `section`
GET /api/catalog/items/{entity_id}/detail removed the enum value `nextUp` from the `query` request parameter `section`

The play-start correction documents the handler's existing required idempotency
key. The handler rejects requests without `playbackInstanceId`; the previous
`position` and `sourceId` fields were copied from unrelated request schemas and
are ignored by the play-start handler. These exact findings correct the
published contract without changing runtime behavior. Remove them after this
corrected snapshot becomes the comparison base.

POST /api/catalog/items/{entity_id}/play-start added the new required request property `playbackInstanceId`
POST /api/catalog/items/{entity_id}/play-start removed the request property `position`
POST /api/catalog/items/{entity_id}/play-start removed the request property `sourceId`

ZenStream 1.13 retires active Last.fm requests. The two administrator
credential operations no longer accept `lastfm` as a configurable provider.
Existing stored Last.fm metadata remains readable. This affects only callers
that explicitly configure or test Last.fm. Remove the two entries when the
comparison base includes the 1.13 provider registry.

PUT /api/admin/metadata/providers/{provider} removed the enum value `lastfm` from the `path` request parameter `provider`
POST /api/admin/metadata/providers/{provider}/test removed the enum value `lastfm` from the `path` request parameter `provider`

ZenStream 1.13 unifies browser authentication. These 87 exact
`api-security-removed` findings record the retirement of the paired `TOKEN`
and `Username` administrator headers. The same browser cookie authentication
requirement remains on every listed operation and now uses the media session
cookie. The server checks the current administrator role and same-origin
policy before accepting administrative writes. Existing administrator
sessions require one sign-in after upgrading. Clients of the retired header
scheme must sign in with `POST /api/admin/login` and send the session cookie.
Remove these entries once the unified-account snapshot is the comparison base.

GET /api/admin/accounts the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/accounts the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PATCH /api/admin/accounts/{target_username} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/artwork-variants/status the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/bazarr/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PUT /api/admin/bazarr/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/calendar/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PUT /api/admin/calendar/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/devices the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
DELETE /api/admin/devices/{device_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/downloads the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/downloads/{asset_id}/retry the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/intro-outro/clear the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/intro-outro/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PUT /api/admin/intro-outro/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/invites the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/invites the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
DELETE /api/admin/invites/{invite_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/jobs the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/jobs/{job_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PATCH /api/admin/jobs/{job_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/jobs/{job_id}/run the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/jobs/{job_id}/runs/{run_id}/terminate the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/jobs/{job_id}/triggers the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
DELETE /api/admin/jobs/{job_id}/triggers/{trigger_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/libraries the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/libraries the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
DELETE /api/admin/libraries/{library_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/libraries/{library_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PATCH /api/admin/libraries/{library_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/libraries/{library_id}/catalog-status the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/libraries/{library_id}/items the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/libraries/{library_id}/move the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/libraries/{library_id}/scan the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/library-items/{entity_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/library-items/{entity_id}/image the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/library-items/{entity_id}/intro-outro the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/library-items/{entity_id}/intro-outro/{kind}.mp3 the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/library-items/{entity_id}/match the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/library-items/{entity_id}/matches the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/library-items/{entity_id}/metadata/refresh the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/library-items/{entity_id}/trickplay/{generation}/{sheet_index}.webp the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/library-jobs/{job_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/logout the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
DELETE /api/admin/lumi/installation the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/lumi/models the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PATCH /api/admin/lumi/models/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
DELETE /api/admin/lumi/models/{model_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PATCH /api/admin/lumi/models/{model_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/lumi/models/{model_id}/cancel the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/lumi/models/{model_id}/download the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/lumi/releases the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PUT /api/admin/lumi/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/lumi/status the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/metadata/languages the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PUT /api/admin/metadata/languages the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/metadata/plugins the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/metadata/providers the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PUT /api/admin/metadata/providers/{provider} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/metadata/providers/{provider}/test the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/metadata/refresh the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/metadata/refresh/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PUT /api/admin/metadata/refresh/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/overview the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/playback/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PUT /api/admin/playback/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/profile the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PATCH /api/admin/profile the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/sessions the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/sessions/{viewer_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/sessions/{viewer_id}/command the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PATCH /api/admin/settings the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/settings/restart-required the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/settings/validate the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/setup the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PATCH /api/admin/setup the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/setup/complete the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/storage the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/trickplay/clear the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/users the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/users the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
DELETE /api/admin/users/{user_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PATCH /api/admin/users/{user_id} the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
GET /api/admin/users/{user_id}/avatar the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
PUT /api/admin/users/{user_id}/libraries the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API
POST /api/admin/users/{user_id}/reset-password the endpoint scheme security `AdminTokenHeader AND AdminUsernameHeader` was removed from the API

The CI gate currently fails on all `ERR` and `WARN` findings. If an exception
is approved with an API change, document the exact HTTP method and path, the
oasdiff finding, the reason it is safe, and the removal condition here. Keep
the ignore entry path-specific and configure the matching `--err-ignore` or
`--warn-ignore` input in the contract workflow. Broad component or wildcard
ignores are not allowed.

The root transfer workflow is retired. These removed endpoints can no longer initiate, approve or commit a transfer. Existing committed-transfer recovery remains available.

POST /api/account/consolidation-preparations/{operation_id}/approve api path removed without deprecation
POST /api/account/consolidation-preparations/{operation_id}/commit api path removed without deprecation
POST /api/account/consolidation-preparations/{operation_id}/observe api path removed without deprecation
POST /api/account/consolidation-preparations/{operation_id}/review api path removed without deprecation
POST /api/account/consolidation-preparations/{operation_id}/stage api path removed without deprecation
POST /api/admin/accounts/consolidation-preparations api path removed without deprecation
POST /api/admin/accounts/consolidation-preparations/{operation_id}/cancel api path removed without deprecation
POST /api/admin/accounts/consolidation-preview api path removed without deprecation
POST /api/admin/accounts/transfer-legacy-role api path removed without deprecation

Administrator sign-in now accepts only current usernames. The legacy alias parameter is intentionally removed to prevent alternate privileged identities.

POST /api/admin/login deleted the `header` request parameter `legacy-username`
POST /api/admin/login removed the request property `legacyUsername`
