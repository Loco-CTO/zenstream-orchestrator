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

The CI gate currently fails on all `ERR` and `WARN` findings. If an exception
is approved with an API change, document the exact HTTP method and path, the
oasdiff finding, the reason it is safe, and the removal condition here. Keep
the ignore entry path-specific and configure the matching `--err-ignore` or
`--warn-ignore` input in the contract workflow. Broad component or wildcard
ignores are not allowed.
