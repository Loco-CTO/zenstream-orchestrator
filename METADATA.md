# Local metadata and artwork

ZenStream accepts Kodi/Jellyfin-style XML NFO sidecars during library scans. An
NFO is indexed as a `metadata` media-file row and its normalized document is
stored under the `local` metadata provider. Local values have highest field
precedence; a configured provider supplies a value only when the NFO does not
contain one. Provider identities found in an NFO are retained alongside the
local identity and are used as normal matching hints.

## Sidecar placement

The scanner chooses the first matching file in the entity's directory, using
the following names before a deterministic directory-order fallback:

| Entity | Preferred sidecar names |
| --- | --- |
| Movie | `movie.nfo`, `<movie-name>.nfo` |
| Series | `tvshow.nfo`, `series.nfo`, `show.nfo` |
| Season | `season.nfo`, `<season-name>.nfo` |
| Episode | `episodedetails.nfo`, `episode.nfo`, `<media-name>.nfo` |
| Artist | `artist.nfo`, `<artist-name>.nfo` |
| Release | `album.nfo`, `release.nfo`, `<album-name>.nfo` |
| Track | `track.nfo`, `recording.nfo`, `<media-name>.nfo` |

A movie file directly in the library root uses its same-stem NFO (for example,
`Example.mkv` and `Example.nfo`). A root-level NFO is not assigned if multiple
video files have that stem. The generic `movie.nfo` name still applies in a
dedicated movie directory.

Generic episode and track names are associated when their directory contains a
single media file. If a directory contains multiple episodes or tracks, use
the media-name form to make the association unambiguous.

Malformed or inaccessible NFO files are ignored. Files larger than 4 MiB are
ignored so metadata parsing remains bounded and cannot delay scanner admission.

## NFO examples

Save each example in the directory for the matching entity, using the preferred
sidecar name from the table above. Elements not needed by an entity can be
omitted.

Movie (`movie.nfo`):

```xml
<movie>
  <title>The Example</title>
  <originaltitle>Example Film</originaltitle>
  <plot>A locally maintained synopsis.</plot>
  <premiered>2026-04-12</premiered>
  <runtime>118</runtime>
  <genre>Science Fiction</genre>
  <actor><name>Alex Example</name><role>Rin</role></actor>
  <director>Sam Example</director>
  <uniqueid type="tmdb">12345</uniqueid>
  <uniqueid type="imdb">tt0123456</uniqueid>
</movie>
```

TV series (`tvshow.nfo`) and an episode (`episodedetails.nfo`):

```xml
<tvshow>
  <title>The Example Show</title>
  <plot>A locally maintained series synopsis.</plot>
  <status>Continuing</status>
  <premiered>2025-09-01</premiered>
  <genre>Drama</genre>
  <uniqueid type="tvdb">54321</uniqueid>
</tvshow>
```

```xml
<episodedetails>
  <title>The First Example</title>
  <season>1</season>
  <episode>2</episode>
  <plot>A locally maintained episode synopsis.</plot>
  <airdate>2025-09-08</airdate>
  <uniqueid type="tvdb">5432102</uniqueid>
</episodedetails>
```

Season artwork and metadata can be kept inside the season directory in
`season.nfo`:

```xml
<season>
  <title>Season One</title>
  <seasonnumber>1</seasonnumber>
  <plot>The first season.</plot>
</season>
```

Music artist (`artist.nfo`), release (`album.nfo`), and track (`track.nfo`):

```xml
<artist>
  <name>Example Artist</name>
  <genre>Electronic</genre>
  <musicbrainz_artistid>11111111-1111-1111-1111-111111111111</musicbrainz_artistid>
</artist>
```

```xml
<album>
  <album>Example Album</album>
  <albumartist>Example Artist</albumartist>
  <artist>Example Artist</artist>
  <releasedate>2026-02-20</releasedate>
  <label>Example Records</label>
  <musicbrainz_releaseid>22222222-2222-2222-2222-222222222222</musicbrainz_releaseid>
</album>
```

```xml
<track>
  <title>Example Track</title>
  <album>Example Album</album>
  <albumartist>Example Artist</albumartist>
  <artist>Example Artist</artist>
  <tracknumber>3</tracknumber>
  <discnumber>1</discnumber>
  <musicbrainz_recordingid>33333333-3333-3333-3333-333333333333</musicbrainz_recordingid>
</track>
```

MusicBrainz IDs are accepted only for the matching entity type. Remote image
URLs in an NFO are retained as metadata references but are not downloaded;
local image files are served only after scanner admission.

## Normalized fields

The parser accepts the common XML spellings used by movie, TV, and music NFOs.
Repeated values preserve file order and are de-duplicated case-insensitively.

| Catalog field | NFO elements |
| --- | --- |
| `title`, `originalTitle` | `title`, `name`, `album`, `originaltitle`, `originalname` |
| `overview`, `description` | `plot`, `description`, `summary`, `outline` |
| `date`, `releaseDate`, `firstAired`, `lastAired`, `year` | `releasedate`, `released`, `premiered`, `firstaired`, `lastaired`, `airdate`, `date`, `year` |
| `runtimeMinutes`, `durationSeconds` | `runtime`, `runtimeminutes`, `duration`, `durationseconds` |
| `seasonNumber`, `episodeNumber` | `seasonnumber`, `episodenumber`, `position` |
| `discNumber`, `trackNumber` | `discnumber`, `tracknumber` |
| `tags`, `genres` | `genre`, `tag`, `style`, `mood` |
| `studios`, `productionCompanies`, `networks` | `studio`, `productioncompany`, `company`, `network` |
| `status`, `airTime`, `originalCountry`, `originalLanguage` | same-named elements plus `country`, `language` |
| `communityRating`, `criticRating` | `communityrating`, `rating`, `userrating`, `criticrating`, `criticscore`, `metascore`, `tomatometer` |
| `people` | `actor`, `director`, `writer`, `producer`, `creator` |
| Music credits | `artist`, `albumartist`, `releaseartist` |
| Music release fields | `album`, `label`, `publisher`, `organization`, `albumtype`, `releasetype`, `secondarytype` |

Remote IDs are read from `<uniqueid type="...">` and the conventional
`tmdbid`, `tvdbid`, `imdbid`, and MusicBrainz `*id` elements. Video IDs are
typed for the owning entity; MusicBrainz IDs are constrained to the matching
artist, release, or recording identity types.

## Optional artist artwork

In **Dashboard → Metadata → Artist artwork**, you can independently enable **Use Deezer artist images** or **Use UtaiteDB artist images**. Both are off by default. Saving does not require restarting the server. No environment variable can enable artist images in place of these administrator settings.

The checkbox confirms existing permission; it doesn't grant rights. Enable a provider only if your permission covers automatic reuse from that provider, downloading and keeping original images on the server, display, and normal client caching. For Deezer, use only with written approval for this application and use, and see the [Deezer Developer Terms](https://developers.deezer.com/termsofuse). The [UtaiteDB database license](https://wiki.vocadb.net/docs/license) excludes user-uploaded pictures. Leave that option off if you lack permission for automatic reuse; a public API image alone is not permission.

To update links for existing artists, run **Refresh media metadata** with **Refresh all indexed media metadata** and **Preserve cached assets**. The server uses a single active MusicBrainz artist relationship for each provider, never a name search or a reused or expired link. Local, custom and existing provider artwork take priority.

For an artist without primary artwork, the first authorized image request can download and store an original raster image from a supported HTTPS provider host. The server does not follow redirects or generate modified variants. After it has stored the image, the artist detail uses the ordinary authenticated, versioned artwork URL, and later reads do not contact the provider. Optional artist images are excluded from offline bundles.

Turning a provider off stops new server reads and downloads from it, but does not delete its saved files or recall copies already in client caches or backups. Clear those copies separately if needed. To purge a provider's server files, turn it off, stop the service, and remove only `metadata-cache/images/deezer/` or `metadata-cache/images/utaitedb/` beside the database. Do not delete the parent image cache.

## Optional UtaiteDB artist enrichment

Set `ZENSTREAM_UTAITE_METADATA=1` in the backend environment or `.env` to opt in, then restart the native backend or recreate the Docker Compose service. The default is off. No UtaiteDB account or key is needed.

On a fresh MusicBrainz artist lookup, ZenStream follows a single exact, active UtaiteDB artist relationship. It does not search UtaiteDB by name, follow redirects or merged IDs, or send local filenames, tags, or credentials. The optional import keeps Japanese, romanized, and English names and the canonical UtaiteDB profile link. It does not change the artist's MusicBrainz ID, title, artwork, or local tags. This text setting does not fetch images, lyrics, or media.

Imported fields are available on the existing full artist detail endpoint, `GET /api/catalog/music/artists/{artist_id}`, under `artist.metadata.providers.musicbrainz.utaitedb`. The nested `source` and `profileUrl` identify UtaiteDB as the source; the MusicBrainz namespace records how the artist was linked. This is backend data only; the shared Web and Desktop artist screen and the Android artist screen do not yet render these fields.

Existing MusicBrainz cache entries are not fetched again just by enabling the option. Use the **Refresh media metadata** task with **Refresh all indexed media metadata** and **Preserve cached assets**, or wait for a future refresh that fetches the artist from MusicBrainz. If a fresh UtaiteDB lookup is unavailable, artist metadata still loads from MusicBrainz and local data; the optional UtaiteDB fields are absent until a later successful lookup. Set `ZENSTREAM_UTAITE_METADATA=0` and restart or recreate the service to stop future requests. Previously imported details disappear after the next successful MusicBrainz refresh for that artist.

## Local artwork

Admitted image files are materialized into the authenticated local artwork
cache. The same matcher is used by the scanner, catalog projection, catalog
image route, and screen-extractor fallback.

| Artwork type | Conventional stems |
| --- | --- |
| Primary | `poster`, `folder`, `cover`, `primary`, `tvshow`, `movie`, `season`, `album`, `front`, `frontcover`, `thumb`, `thumbnail` |
| Backdrop | `backdrop`, `fanart`, `background`, `landscape` |
| Logo | `logo`, `clearlogo`, `clear-logo` |
| Banner | `banner` |

Names are case-insensitive, and trailing numeric variants such as
`poster-2.jpg` and `fanart_03.webp` are accepted. Movie, series, season,
episode, artist, release, and track entities can each own local artwork;
season artwork is read from the season directory, while music artists and
releases read their own directory-level artwork.

Local artwork takes precedence over provider artwork for the served image, and
the previous provider selection is retained as a fallback if the local file is
removed.

## Bundled metadata plugins

Open **Providers** at `/admin/providers/` or use the existing Metadata page. Both use the same administrator session and credential store. TMDB accepts a v3 key or v4 read token. TheTVDB accepts a key and optional subscriber PIN. Last.fm accepts an API key. MusicBrainz and Cover Art Archive need no credentials. Language, local artwork, refresh and fallback rules remain on the Metadata page.

Use **Test new key** before replacing a credential or **Test saved key** to verify an existing one without retrieving it. **Validate and save** validates before writing. Supply the PIN again when replacing a TheTVDB key. Saving Last.fm retains the existing missing-metadata backfill. Clearing a credential leaves provider IDs, cached documents, artwork and local metadata intact. A running request may finish with the old key. The next client lookup in the same server process picks up the change.

Preserve the database and original `SECRET_KEY` together. The upgrade uses existing encrypted rows in place. No import, rescan or key rotation is required.

### Adapter and API compatibility

The trusted registry in `orchestrator/app/metadata_plugins.py` binds stable provider IDs to client factories, credential formats and optional PIN support. New adapters ship with the server and implement the operations used by their media types. The dashboard cannot upload executable plugins or redirect keys to arbitrary endpoints.

Authenticated administrators can read `GET /api/admin/metadata/plugins` for redacted descriptors. The dashboard sends `PUT /api/admin/metadata/providers/{provider}?redact=true` and uses `POST /api/admin/metadata/providers/{provider}/test` with `{"useStored":true}` for a saved credential. Test calls do not save credentials. Keep the legacy administrator GET and default PUT responses private. They retain TMDB and TheTVDB credential readback for older clients. Never log credential request bodies or legacy responses.
