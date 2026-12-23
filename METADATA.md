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

In **Admin → Providers**, you can independently enable **Use Deezer artist images** or **Use UtaiteDB artist images**. Both are off by default. Saving does not require restarting the server. No environment variable can enable artist images in place of these administrator settings.

The checkbox confirms existing permission; it doesn't grant rights. Enable a provider only if your permission covers automatic reuse from that provider, downloading and keeping original images on the server, display, and normal client caching. For Deezer, use only with written approval for this application and use, and see the [Deezer Developer Terms](https://developers.deezer.com/termsofuse). The [UtaiteDB database license](https://wiki.vocadb.net/docs/license) excludes user-uploaded pictures. Leave that option off if you lack permission for automatic reuse; a public API image alone is not permission.

To update links for existing artists, run **Refresh media metadata** with **Refresh all indexed media metadata** and **Preserve cached assets**. The server uses a single active MusicBrainz artist relationship for each provider, never a name search or a reused or expired link. Local, custom and existing provider artwork take priority.

For an artist without primary artwork, the first authorized image request can download and store an original raster image from a supported HTTPS provider host. The server does not follow redirects or generate modified variants. After it has stored the image, the artist detail uses the ordinary authenticated, versioned artwork URL, and later reads do not contact the provider. Optional artist images are excluded from offline bundles.

Turning a provider off stops new server reads and downloads from it, but does not delete its saved files or recall copies already in client caches or backups. Clear those copies separately if needed. To purge a provider's server files, turn it off, stop the service, and remove only `metadata-cache/images/deezer/` or `metadata-cache/images/utaitedb/` beside the database. Do not delete the parent image cache.

## Optional UtaiteDB artist enrichment

Enable text enrichment in **Admin → Providers** or set `ZENSTREAM_UTAITE_METADATA=1` in the backend environment or `.env` to opt in, then restart the native backend or recreate the Docker Compose service. The default is off. No UtaiteDB account or key is needed.

On a fresh MusicBrainz artist lookup, ZenStream follows a single exact, active UtaiteDB artist relationship. It does not search UtaiteDB by name, follow redirects or merged IDs, or send local filenames, tags, or credentials. The optional import keeps Japanese, romanized, and English names and the canonical UtaiteDB profile link. It does not change the artist's MusicBrainz ID, title, artwork, or local tags. This text setting does not fetch images, lyrics, or media.

Imported fields are available on the existing full artist detail endpoint, `GET /api/catalog/music/artists/{artist_id}`, under `artist.metadata.providers.musicbrainz.utaitedb`. The nested `source` and `profileUrl` identify UtaiteDB as the source; the MusicBrainz namespace records how the artist was linked. This is backend data only; the shared Web and Desktop artist screen and the Android artist screen do not yet render these fields.

Existing MusicBrainz cache entries are not fetched again just by enabling the option. Use the **Refresh media metadata** task with **Refresh all indexed media metadata** and **Preserve cached assets**, or wait for a future refresh that fetches the artist from MusicBrainz. If a fresh UtaiteDB lookup is unavailable, artist metadata still loads from MusicBrainz and local data; existing linked details can be retained. Set `ZENSTREAM_UTAITE_METADATA=0` and restart or recreate the service to stop future requests. Disabling enrichment does not purge prior imports.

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

Manage the server at `/admin/providers/`. Use the Metadata page for language, matching, refresh and local artwork preferences. The server ships a fixed registry in `orchestrator/app/metadata_plugins.py`. Administrators cannot upload code or change credential destinations.

| ID | Role and data sent | Credential | New setup | Storage and fallback |
| --- | --- | --- | --- | --- |
| local | Embedded tags, NFO, local images, FFmpeg probing and extraction, embedded and sidecar lyrics. No provider request. | None | Always available | Files stay in place. Local metadata cache and catalogue projections retain titles including unmatched albums. |
| tmdb | Primary film, series and episode searches and IDs, localized details, posters and backdrops | Personal v3 key or v4 read token | Enabled but inactive without credentials | Server metadata and image cache. Use existing matches, other configured sources or local files on misses. |
| tvdb | Primary series, episode and film searches and IDs, details and artwork | API key and optional subscriber PIN | Enabled but inactive without credentials | Same server caches. Keep local corrections and existing IDs. |
| musicbrainz | Music search terms and IDs for artists, releases, recordings and relationships | None | Off | Normalized server cache and provider associations. Local tags remain usable independently. |
| coverartarchive | Release or release-group IDs during MusicBrainz lookups | None | Off | Requires MusicBrainz for discovery. Server image cache with local cover fallback. |
| utaitedb | Optional artist names and profile from an exact MusicBrainz relationship, separately authorized portraits | None | Both off | Existing nested provenance and licensed image cache. Never replaces the primary match. |
| deezer | Linked artist ID and licensed portrait only | No user API key in this adapter. Written authorization required. | Off | Server original only. Use local or fallback artwork when unavailable. |
| netease | Existing lyrics fallback sends artist and title on a local miss | None | Off | On-demand result and client download where supported. No catalogue matching or new scraping. |

### Upgrade from 1.12.1

Back up the database, original `SECRET_KEY`, settings, artwork and download directories together. Keep the originals for rollback. No reimport, credential rotation or cache purge is needed. New setup stores explicit false values for MusicBrainz and Cover Art Archive. Missing switch rows on existing installations preserve previous availability. Stored restrictions remain effective. NetEase without an explicit setting now defaults to off. A saved launcher 1 may have originated from an old default and is treated as explicit. Review it before upgrade. Clear the override to manage it centrally.

Last.fm has no active client, lookup, scan job or key editor. Historical associations, cached provenance and encrypted credential rows are retained without exporting secrets. Deezer does not replace Last.fm biography, tag, similarity or name matching. Use local corrections or MusicBrainz. Review [Deezer terms](https://developers.deezer.com/termsofuse) and [image exclusions](https://wiki.vocadb.net/docs/license) before enabling portraits. Provider consent alone grants no distribution rights. Neither portrait source enters offline manifests. Keep existing client files and use eligible server artwork or placeholders. Trailer links, update checks and external sharing are separate from catalogue providers.

### Administration and refresh

Use **Test new key** before replacement or **Test saved key** without retrieving the value. Enable the provider before validation and re-enter any TheTVDB PIN on replacement. Check account authorization for rejected credentials and retry later for rate limits or outages. Do not ship private application keys. Encrypted keys require the original server secret. See [TMDB](https://developer.themoviedb.org/docs/faq) and [TheTVDB](https://thetvdb.com/api-information) for external registration.

Administrator GET `/api/admin/metadata/plugins` reports capabilities, switches and process-local observations. Untested is not proof of connectivity. PUT `/api/admin/metadata/providers/{provider}` accepts a standalone boolean field `enabled` for tmdb, tvdb, musicbrainz and coverartarchive, or the existing credential or clear payload for keyed providers. POST the same path with `/test` and `{"useStored":true}` to test a saved key. Legacy routes still accept their request formats. Responses omit stored secrets even without the redact query. Older tools relying on plaintext readback must use configured status instead. Never log request bodies. Text and lyrics use server settings. Licensed portraits use the existing artist-artwork settings.

A running request may finish. Switches and credential changes govern subsequent lookups. Enabling does not force refresh. Preserve assets during normal refresh and verify corrections before replacing caches. Adapters use bounded timeouts and provider-specific retry policies. Rate limits can delay enrichment. Failed optional enrichment leaves primary metadata usable. New remote image fetches and redirects are restricted to recognized HTTPS provider and archive hosts. Unrecognized custom image hosts may require local artwork. Existing files remain on disk.
