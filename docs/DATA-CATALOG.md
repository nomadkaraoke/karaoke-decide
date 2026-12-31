# Music Data Catalog

This document describes all music data available in BigQuery for use in features and recommendations.

> **Last Updated:** 2026-09-28 (ListenBrainz listening popularity added, refreshed by the `lb-refresh` job)
>
> **Location:** `nomadkaraoke.karaoke_decide.*`

## Data Sources

1. **MusicBrainz Database Dumps** (Primary - refreshed weekly):
   - Full artist catalog from MusicBrainz (~3.0M artists)
   - Recording catalog (~40.3M recordings)
   - Community-curated tags/genres (~766K)
   - MBID↔Spotify ID mappings (~455K, from MusicBrainz artist→Spotify URL relationships)
   - Merge redirects (old MBID → current MBID) for artists and recordings
   - ✅ Automated weekly (Sun 10:00 UTC) via Cloud Run Job `mb-refresh`
     (`karaoke_decide/etl/musicbrainz_refresh.py`, infra in `infrastructure/__main__.py`).
     Loads the latest [full export](https://data.metabrainz.org/pub/musicbrainz/data/fullexport/),
     rebuilds every table below in `musicbrainz_staging`, validates (row-count bounds + canaries),
     then copies to prod. A failed run leaves prod untouched and logs an ERROR.
   - Download etiquette (both `mb-refresh` and `lb-refresh`, `refresh_common.cache_archive`): each
     dump archive is fetched **once per dump**, over one connection, into
     `gs://nomadkaraoke-musicbrainz-data/staging/[listenbrainz/]archives/<dump_id>/`. A stall or
     disconnect resumes with an HTTP `Range` request (`If-Range` on the ETag, so a replaced file is
     never spliced; up to 10 resumes, linear backoff). Extraction then streams from that GCS copy, and
     retries and `--force` reruns reuse it without contacting data.metabrainz.org. The bucket's 3-day
     `staging/` lifecycle rule deletes it.
   - Check freshness: `SELECT * FROM karaoke_decide.mb_refresh_log ORDER BY finished_at DESC LIMIT 5`,
     or the `mb_dump` label on any `mb_*` table (`bq show karaoke_decide.mb_artists`)

2. **Spotify July 2025 Dataset** (Enrichment - static snapshot):
   - From [Anna's Archive Spotify dataset](https://annas-archive.org/datasets/spotify_2025_07)
   - **Metadata Torrent** (~200GB): Track, album, artist metadata + audio features
   - **Audio Analysis Torrent** (~3.88TB): Detailed audio analysis with sections, beats, bars, etc.

3. **MLHD+ Artist Similarity** (Recommendations):
   - Derived from Music Listening Histories Dataset (583K Last.fm users)
   - 1.5M artist similarity pairs based on co-occurrence in listening histories
   - Used for "Listeners of X also like Y" recommendations

4. **Karaoke Catalog** (Core feature data):
   - 281,007 karaoke songs from KaraokeNerds (refreshed daily)
   - 58,825 community tracks with YouTube URLs (refreshed daily)
   - Links to MusicBrainz recordings (58.9% coverage)
   - Source: Daily automated ETL from karaokenerds.com API
   - ✅ Automated daily via Cloud Function `kn-data-sync` in `nomadkaraoke` project
   - Raw exports archived in `gs://nomadkaraoke-kn-data/`

5. **Divebar Community Karaoke** (Community track catalog):
   - 48,533 karaoke files from 62 community brands (refreshed daily)
   - Formats: ZIP (20K), MP4 (20K), CDG+MP3 (7K), AVI (664), MKV (110)
   - Source: [diveBar Karaoke Google Drive](https://drive.google.com/drive/folders/1zxnSZcE03gzy0YVGOdnTrEIi8It_3Wu8)
   - ✅ Automated daily via Cloud Function `divebar-mirror` in `nomadkaraoke` project
   - Cross-referenced with KN catalog: 85,826 matches (17,124 KN songs ↔ 22,863 Divebar files)

6. **ListenBrainz Listening Statistics** (Popularity - refreshed every ~2 weeks):
   - Real, current listen counts per artist and recording, keyed by MusicBrainz MBIDs
     (joins straight onto `mb_artists` / `mb_recordings`). The fresh popularity signal;
     `spotify_tracks.popularity` is a static July 2025 snapshot.
   - Source: the statistics dump in each [ListenBrainz full export](https://data.metabrainz.org/pub/musicbrainz/listenbrainz/fullexport/)
     (1st + 15th of each month, CC0). Per-user top-1,000 lists, summed across users, so the
     long tail is slightly undercounted; fine for ranking.
   - ✅ Automated via Cloud Run Job `lb-refresh` (Mon + Thu 11:00 UTC; no-op unless a new export exists)
     (`karaoke_decide/etl/listenbrainz_refresh.py`). Same staging → validate → publish pattern as `mb-refresh`.
   - Check freshness: `SELECT * FROM karaoke_decide.lb_refresh_log ORDER BY finished_at DESC LIMIT 5`,
     or the `lb_dump` label on any `lb_*` table
   - A bad export is tried once. If an export fails validation (or ships an empty statistics file, which
     is caught right after extraction, before the BigQuery load), the run logs one ERROR and records
     status `invalid`. Later runs skip that export with a WARNING and wait for the next one;
     `run --force` retries it. Download, load and publish failures (`failed`, `partial_publish`) are
     retried on every run as before.
   - Stale data (no successful refresh in over 35 days; 14 for `mb-refresh`) logs one ERROR per stale
     episode: `ListenBrainz data is stale: no successful refresh in over 35 days (last: <export>)`,
     plus `; newest export <id> failed validation` when that is why. The Cloud Run execution that alerts
     writes a `stale_alert` row to the log table, and later runs log the same text at WARNING until a
     refresh succeeds (a run from a terminal never writes the row). The exact age is in an INFO line.
   - Only a verdict on the export alone makes it `invalid`: an empty statistics file, a row count
     outside `ROW_COUNT_BOUNDS`, or a canary that reads only staging. Everything else is `failed` and
     retried: the `recordings_join_musicbrainz` canary (it reads prod `mb_recordings`, so a stale table
     of ours can fail it; listed in `listenbrainz_sql.CANARIES_USING_OTHER_PROD_DATA`), a BigQuery error
     while validating, or `publish` with no staging tables. If both kinds fail in one run it is `invalid`.

## Table Summary

### MusicBrainz Tables (Primary)

Row counts as of dump `20260926-002121`; all rebuilt weekly by `mb-refresh`.

| Table | Row Count | Description |
|-------|-----------|-------------|
| `mb_artists` | 2,995,592 | Full MusicBrainz artist catalog |
| `mb_recordings` | 40,341,425 | MusicBrainz recording catalog |
| `mb_artist_tags` | 765,754 | Community-sourced tags/genres |
| `mb_recording_isrc` | 6,412,906 | ISRC codes for recordings |
| `mbid_spotify_mapping` | 455,248 | MBID to Spotify ID mappings (one per artist) |
| `mb_artist_redirects` | 90,159 | Merged artists: `old_mbid` → `artist_mbid` |
| `mb_recording_redirects` | 5,071,377 | Merged recordings: `old_mbid` → `recording_mbid` |
| `mb_artists_normalized` | 2,995,592 | Pre-joined for fast search |
| `mb_recordings_enriched` | 53,679,830 | Derived: recordings ⋈ ISRC ⋈ Spotify, clustered for search (see below) |
| `karaoke_recording_links` | 177,420 | Karaoke songs → MB recordings |
| `mb_release_groups` | new (v0.11.0) | "Albums": every release group, with MB's own `first_release_date`, type, rating, tags |
| `mb_releases` | new (v0.11.0) | Editions of each release group: earliest date, countries, labels, formats |
| `mb_tracks` | new (v0.11.0) | Every track on every release (tracklists; recording → releases) |
| `mb_release_tracks` | new (v0.14.0) | `mb_tracks` clustered by release + recording disambiguation: cheap tracklist-by-release lookups (karaoke-gen Bulk album mode) |
| `mb_artist_credit_artists` | new (v0.11.0) | Artist credit → artist MBIDs (find releases/recordings by artist MBID) |
| `mb_refresh_log` | — | One row per refresh run (dump, status, row counts, error). Same statuses as `lb_refresh_log` |
| `isrc_spotify_mapping` | 17,012,103 | View: ISRC cross-reference |

### ListenBrainz Tables (Popularity)

Row counts as of export `2663-20260915-000002` (84,850 users with all-time stats; 64,267 this year).

| Table | Row Count | Description |
|-------|-----------|-------------|
| `lb_recording_popularity` | 25,716,524 | Listens + listeners per recording MBID, per stats range |
| `lb_artist_popularity` | 3,610,639 | Listens + listeners per artist MBID, per stats range |
| `lb_user_artist_listens` | 29,599,461 | Per-user all-time top artists (collaborative filtering input) |
| `lb_stats_ranges` | 18 | Users + period covered per (entity, stats range) |
| `lb_refresh_log` | — | One row per refresh run (export, status, row counts, error). Status: `success`, `failed` (retried next run), `invalid` (the export failed validation; not retried), `partial_publish`. A `stale_alert` row is not a run: it marks that the stale-data alert was sent |

### Spotify Tables (Enrichment)

| Table | Row Count | Description |
|-------|-----------|-------------|
| `spotify_track_artists` | 348M | Track-to-artist mapping (many-to-many) |
| `spotify_audio_analysis_sections` | **325M** | Song sections with timing and musical properties |
| `spotify_tracks` | 256M | Track metadata (title, artist, popularity) |
| `spotify_audio_features` | 230M | Audio features (danceability, energy, etc.) |
| `spotify_albums` | 59M | Album metadata |
| `spotify_audio_analysis_tracks` | **33.5M** | Track-level audio analysis summary |
| `spotify_artists` | 15M | Artist metadata |
| `spotify_artist_genres` | 2.2M | Artist-to-genre mapping (768 unique genres) |
| `spotify_popularity_by_artist_title` | 38.8M | Derived: MAX(popularity) per lowercased (artist, title), clustered (see below) |

### MLHD+ Tables (Recommendations)

| Table | Row Count | Description |
|-------|-----------|-------------|
| `mlhd_artist_similarity` | 1,505,697 | Artist pairs with similarity scores |

### Karaoke Catalog

| Table | Row Count | Description |
|-------|-----------|-------------|
| `karaokenerds_raw` | 281,007 | Full karaoke song catalog (daily refresh) |
| `karaokenerds_community` | 58,825 | Community tracks with YouTube URLs (daily refresh) |

### Divebar Community Catalog

| Table | Row Count | Description |
|-------|-----------|-------------|
| `divebar_catalog` | 48,533 | Indexed files from Divebar Google Drive (daily refresh) |
| `kn_divebar_xref` | 85,826 | Cross-reference: KN songs ↔ Divebar files (daily rebuild) |

---

## MusicBrainz Tables

### mb_artists

Primary artist catalog from MusicBrainz database dumps.

| Column | Type | Description |
|--------|------|-------------|
| `artist_mbid` | STRING | MusicBrainz UUID (primary key) |
| `name` | STRING | Artist name |
| `sort_name` | STRING | Name for alphabetical sorting |
| `disambiguation` | STRING | Disambiguator (e.g., "UK rock band") |
| `artist_type` | STRING | "Person", "Group", "Orchestra", etc. |
| `begin_year` | INT64 | Year artist/band started |
| `end_year` | INT64 | Year artist/band ended (if applicable) |
| `area_name` | STRING | Country or region |
| `gender` | STRING | For solo artists |
| `name_normalized` | STRING | Lowercase normalized for search |

**Example Query - Search artists:**
```sql
SELECT artist_mbid, name, disambiguation, artist_type
FROM `nomadkaraoke.karaoke_decide.mb_artists`
WHERE name_normalized LIKE 'radiohead%'
LIMIT 10
```

### mb_artist_tags

Community-sourced tags (genres, styles, descriptors).

| Column | Type | Description |
|--------|------|-------------|
| `artist_mbid` | STRING | MusicBrainz UUID |
| `tag_name` | STRING | Tag name (e.g., "alternative rock") |
| `vote_count` | INT64 | Community vote count |

**Example Query - Get top tags for an artist:**
```sql
SELECT tag_name, vote_count
FROM `nomadkaraoke.karaoke_decide.mb_artist_tags`
WHERE artist_mbid = 'a74b1b7f-71a5-4011-9441-d0b5e4122711'  -- Radiohead
ORDER BY vote_count DESC
LIMIT 5
```

### mbid_spotify_mapping

Maps MusicBrainz IDs to Spotify artist IDs.

| Column | Type | Description |
|--------|------|-------------|
| `artist_mbid` | STRING | MusicBrainz UUID |
| `spotify_artist_id` | STRING | Spotify artist ID |
| `artist_name` | STRING | Artist name (for reference) |

### mb_artists_normalized

Pre-joined view for efficient artist search with Spotify enrichment.

| Column | Type | Description |
|--------|------|-------------|
| `artist_mbid` | STRING | MusicBrainz UUID |
| `artist_name` | STRING | Artist name |
| `name_normalized` | STRING | Lowercase normalized |
| `disambiguation` | STRING | Disambiguator |
| `artist_type` | STRING | Type of artist |
| `begin_year` | INT64 | Start year |
| `area_name` | STRING | Country/region |
| `spotify_artist_id` | STRING | Spotify ID (nullable) |
| `popularity` | INT64 | Spotify popularity (default 50) |
| `spotify_genres` | ARRAY<STRING> | Spotify genres |
| `mb_tags` | ARRAY<STRING> | Top 5 MusicBrainz tags |

**Example Query - Search with enrichment:**
```sql
SELECT artist_mbid, artist_name, popularity, mb_tags, spotify_genres
FROM `nomadkaraoke.karaoke_decide.mb_artists_normalized`
WHERE name_normalized LIKE 'green%'
  AND popularity >= 60
ORDER BY popularity DESC
LIMIT 10
```

### mb_recordings

MusicBrainz recording catalog (songs/tracks).

| Column | Type | Description |
|--------|------|-------------|
| `recording_mbid` | STRING | MusicBrainz UUID (primary key) |
| `title` | STRING | Recording title |
| `length_ms` | INT64 | Duration in milliseconds |
| `artist_credit` | STRING | Display string (e.g., "Artist feat. Other") |
| `artist_credit_id` | INT64 | FK for future use |
| `disambiguation` | STRING | Disambiguator (e.g., "live version") |
| `video` | BOOLEAN | Whether this is a video recording |
| `name_normalized` | STRING | Lowercase normalized for search |

**Example Query - Search recordings:**
```sql
SELECT recording_mbid, title, artist_credit
FROM `nomadkaraoke.karaoke_decide.mb_recordings`
WHERE name_normalized LIKE 'bohemian%'
LIMIT 10
```

### Cost-optimized derived tables

BigQuery bills per byte scanned; request-path queries must NOT join the raw
`mb_recordings` × `mb_recording_isrc` × `spotify_tracks` tables (~15 GiB/call)
or `karaokenerds_raw` × `spotify_tracks` (~11 GiB/call). Use these instead. Both
are built by `scripts/create_cost_optimized_tables.py`; `mb_recordings_enriched`
is also rebuilt weekly by `mb-refresh`. **Re-run the script after reloading Spotify data**.

| Table | Clustered on | Replaces | Billed/call |
|-------|--------------|----------|-------------|
| `mb_recordings_enriched` | `name_normalized, artist_normalized` | 3-way LEFT JOIN in `search_recordings` / `get_recording_by_mbid` | ~15 GiB → ~50 MiB |
| `spotify_popularity_by_artist_title` | `artist_lower, title_lower` | `spotify_tracks` join in recommendation KN queries | ~11 GiB → ~150 MiB (by artist) / ~1.7 GiB (popular) |

`mb_recordings_enriched` columns: `recording_mbid, title, artist_credit, length_ms,
disambiguation, name_normalized, artist_normalized` (NFD + strip combining marks,
same as `_normalize_unicode`), `spotify_track_id, spotify_popularity` (NULL when no
ISRC/Spotify match; one row per matching Spotify track, same fan-out as the join).

`spotify_popularity_by_artist_title` keeps only `popularity > 0` rows — equivalent
for consumers using `COALESCE(MAX(popularity), 0)`.

All app BigQuery clients set `maximum_bytes_billed` (see
`karaoke_decide/services/bq_limits.py`). The cap is checked against the
*pre-pruning* dry-run estimate (~6.3 GiB for `mb_recordings_enriched`), not the
bytes actually billed after clustering.

### mb_recording_isrc

ISRC codes for MusicBrainz recordings (for cross-referencing with Spotify).

| Column | Type | Description |
|--------|------|-------------|
| `recording_mbid` | STRING | MusicBrainz recording UUID |
| `isrc` | STRING | ISRC code (12 characters) |

**Example Query - Find recording by ISRC:**
```sql
SELECT ri.recording_mbid, r.title, r.artist_credit
FROM `nomadkaraoke.karaoke_decide.mb_recording_isrc` ri
JOIN `nomadkaraoke.karaoke_decide.mb_recordings` r
  ON ri.recording_mbid = r.recording_mbid
WHERE ri.isrc = 'GBAYE0601498'  -- Bohemian Rhapsody
```

### karaoke_recording_links

Links karaoke catalog songs to MusicBrainz recordings.

| Column | Type | Description |
|--------|------|-------------|
| `karaoke_id` | INT64 | FK to karaokenerds_raw.Id |
| `recording_mbid` | STRING | MusicBrainz recording UUID |
| `spotify_track_id` | STRING | Spotify track ID (if matched via ISRC) |
| `match_method` | STRING | "isrc" or "exact_name" |
| `match_confidence` | FLOAT64 | 0.95 for ISRC, 0.80 for name match |

**Coverage:** 162,314 / 275,809 karaoke songs (58.9%)

**Example Query - Get linked recordings for karaoke songs:**
```sql
SELECT k.Artist, k.Title, krl.recording_mbid, krl.match_method
FROM `nomadkaraoke.karaoke_decide.karaokenerds_raw` k
JOIN `nomadkaraoke.karaoke_decide.karaoke_recording_links` krl
  ON k.Id = krl.karaoke_id
WHERE k.Artist = 'Queen'
```

### Full mirror: `musicbrainz` dataset (every dump table)

Since v0.12.0, `mb-refresh` also publishes **every** table from `mbdump.tar.bz2` (236 core
tables) and `mbdump-derived.tar.bz2` (34: tags, ratings, annotations, `*_meta`) to
`nomadkaraoke.musicbrainz.<table>`. Tables keep MusicBrainz's own names, columns and integer
keys, so the official schema docs apply as-is: https://musicbrainz.org/doc/MusicBrainz_Database/Schema.
The `karaoke_decide.mb_*` tables above are app-shaped extracts. Use the mirror for anything they
don't cover: works and songwriters, relationships (`l_*` + `link`/`link_type`), aliases, labels,
events, genres and tags, cover-art presence, and so on.

- Types: integers become INT64, booleans BOOL, timestamps TIMESTAMP. Everything else stays STRING
  (UUIDs, text, Postgres arrays kept verbatim as `{1,2}`). Strings are decoded from PG COPY escapes;
  empty strings stay `''` and are not turned into NULL.
- Clustered by `gid` (MBID) where a table has one, else by its first column (`id` or FK), so
  MBID lookups are cheap.
- Columns come from `karaoke_decide/etl/musicbrainz_schema.json`, generated from musicbrainz-server
  by `scripts/gen_musicbrainz_schema.py`. After a MusicBrainz schema change (SCHEMA_SEQUENCE bump,
  a few times a year), re-run it and commit the result.
- Best-effort per table: the mirror is built after the app tables are published. A table that fails
  to load, cast or sanity-check keeps last week's copy and logs a WARNING
  with the details. The run then logs ONE ERROR listing every kept table and the first error, so the
  error monitor raises one alert per bad run, not one per table. It never fails the run. `mb_refresh_log.row_counts` records
  `mirror_tables_published` / `mirror_tables_skipped`, and each table carries the `mb_dump` label.
- The row-count check blocks a table only if it drops below 90% of last week's rows, by 50+ rows, AND
  by 1,000+ rows or to under 25% of last week's rows. Tiny tables churn by a few rows a week, and one
  upstream bulk edit or revert can move a small relation table by hundreds.
- Skip it with `run --skip-mirror` / `publish --skip-mirror`.

```sql
-- Genres of an album (genres are user tags whose name is in the genre table)
SELECT t.name, rgt.count
FROM `nomadkaraoke.musicbrainz.release_group` rg
JOIN `nomadkaraoke.musicbrainz.release_group_tag` rgt ON rgt.release_group = rg.id
JOIN `nomadkaraoke.musicbrainz.tag` t ON t.id = rgt.tag
JOIN `nomadkaraoke.musicbrainz.genre` g ON g.name = t.name
WHERE rg.gid = 'b1392450-e666-3926-a536-22c65f834433'   -- OK Computer
ORDER BY rgt.count DESC;

-- Songwriters of a recording's work(s)
SELECT w.name AS work, a.name AS writer, lt.name AS role
FROM `nomadkaraoke.musicbrainz.recording` r
JOIN `nomadkaraoke.musicbrainz.l_recording_work` lrw ON lrw.entity0 = r.id
JOIN `nomadkaraoke.musicbrainz.work` w ON w.id = lrw.entity1
JOIN `nomadkaraoke.musicbrainz.l_artist_work` law ON law.entity1 = w.id
JOIN `nomadkaraoke.musicbrainz.link` l ON l.id = law.link
JOIN `nomadkaraoke.musicbrainz.link_type` lt ON lt.id = l.link_type
JOIN `nomadkaraoke.musicbrainz.artist` a ON a.id = law.entity0
WHERE r.gid = '70595637-9310-45f2-a266-58f8de4874a7'     -- Creep
  AND lt.name IN ('writer', 'composer', 'lyricist');
```

### Release tables (albums, editions, tracklists)

Added in v0.11.0, built by `mb-refresh` from the `release*`, `medium`, `track` and
`artist_credit_name` dump tables plus `release_group_meta` / `release_group_tag` from the
derived archive. Before this, album data only came from the July-2025 Spotify snapshot
(`spotify_albums`).

**`mb_release_groups`** (clustered by `artist_normalized, name_normalized`) — one row per album/single/EP:

| Column | Type | Notes |
|--------|------|-------|
| `release_group_mbid` | STRING | |
| `title`, `artist_credit` | STRING | Display strings |
| `artist_credit_id` | INT64 | Join to `mb_artist_credit_artists` |
| `primary_type` | STRING | Album / Single / EP / Broadcast / Other |
| `secondary_types` | ARRAY<STRING> | Compilation, Live, Soundtrack, Remix, … (empty = studio) |
| `first_release_date` | STRING | `YYYY`, `YYYY-MM` or `YYYY-MM-DD`, from MusicBrainz's `release_group_meta` (same as the MB API) |
| `first_release_year` | INT64 | |
| `release_count` | INT64 | Number of editions |
| `rating`, `rating_count` | INT64 | Community rating 0–100 |
| `tags` | ARRAY<STRING> | Top 5 release-group tags by votes |
| `name_normalized`, `artist_normalized` | STRING | Accent-folded `norm()` (`'Maxïmo Park'` → `'maximo park'`) |

**`mb_releases`** (clustered by `release_group_mbid`): `release_mbid, release_group_mbid, title,
artist_credit, artist_credit_id, status` (Official/Promotion/Bootleg/…), `packaging, language,
release_date` (earliest release event), `release_year, countries` (ISO codes, incl. `XW`/`XE`),
`labels` (ARRAY<STRUCT<name, catalog_number>>), `formats` (e.g. `["CD"]`), `medium_count,
track_count, barcode, disambiguation`.

**`mb_tracks`** (clustered by `recording_mbid, release_mbid`): `track_mbid, recording_mbid,
release_mbid, release_group_mbid, medium_position, medium_format, track_position, track_number,
title, artist_credit, length_ms`.

**`mb_release_tracks`** (clustered by `release_group_mbid, release_mbid`): the same rows as
`mb_tracks` minus `track_mbid`, plus `recording_disambiguation`. Use it for "tracklist of this
release/album": filtering on `release_group_mbid` (+ `release_mbid`) reads a few MB, versus
~9 GB for a `release_mbid` filter on `mb_tracks`.

**`mb_artist_credit_artists`** (clustered by `artist_mbid`): `artist_credit_id, position,
artist_mbid, credited_name, join_phrase`.

```sql
-- Studio albums by an artist (by MBID), oldest first
SELECT rg.title, rg.first_release_date, rg.release_count
FROM `nomadkaraoke.karaoke_decide.mb_artist_credit_artists` aca
JOIN `nomadkaraoke.karaoke_decide.mb_release_groups` rg USING (artist_credit_id)
WHERE aca.artist_mbid = 'a74b1b7f-71a5-4011-9441-d0b5e4122711'   -- Radiohead
  AND rg.primary_type = 'Album' AND ARRAY_LENGTH(rg.secondary_types) = 0
ORDER BY rg.first_release_date;

-- Original release date of an album by name
SELECT title, artist_credit, primary_type, first_release_date
FROM `nomadkaraoke.karaoke_decide.mb_release_groups`
WHERE artist_normalized = 'radiohead' AND name_normalized = 'ok computer';

-- Albums a recording appears on
SELECT DISTINCT rg.title, rg.primary_type, rg.secondary_types, rg.first_release_date
FROM `nomadkaraoke.karaoke_decide.mb_tracks` t
JOIN `nomadkaraoke.karaoke_decide.mb_release_groups` rg USING (release_group_mbid)
WHERE t.recording_mbid = '70595637-9310-45f2-a266-58f8de4874a7'  -- Creep
ORDER BY rg.first_release_date;
```

### isrc_spotify_mapping (View)

Cross-reference view joining MB recordings to Spotify tracks via ISRC.

| Column | Type | Description |
|--------|------|-------------|
| `isrc` | STRING | Shared ISRC code |
| `recording_mbid` | STRING | MusicBrainz recording UUID |
| `spotify_track_id` | STRING | Spotify track ID |
| `spotify_title` | STRING | Spotify track title |
| `spotify_artist` | STRING | Spotify artist name |
| `mb_title` | STRING | MusicBrainz recording title |
| `mb_artist` | STRING | MusicBrainz artist credit |

**Example Query - Find Spotify track for MB recording:**
```sql
SELECT *
FROM `nomadkaraoke.karaoke_decide.isrc_spotify_mapping`
WHERE recording_mbid = 'some-uuid'
```

---

## Spotify Metadata Tables

### spotify_tracks

Primary track information with denormalized artist data.

```sql
SELECT * FROM `nomadkaraoke.karaoke_decide.spotify_tracks` LIMIT 5
```

| Column | Type | Description |
|--------|------|-------------|
| `spotify_id` | STRING | Spotify track ID (e.g., "6dOtVTDdiauQNBQEDOtlAB") |
| `title` | STRING | Track title |
| `isrc` | STRING | International Standard Recording Code |
| `popularity` | INTEGER | 0-100 popularity score (higher = more popular) |
| `duration_ms` | INTEGER | Track duration in milliseconds |
| `explicit` | BOOLEAN | Whether track has explicit content |
| `artist_name` | STRING | Primary artist name (denormalized) |
| `artist_spotify_id` | STRING | Primary artist Spotify ID |
| `artist_popularity` | INTEGER | Primary artist popularity (0-100) |
| `artist_followers` | INTEGER | Primary artist follower count |

**Example Query - Find popular tracks:**
```sql
SELECT title, artist_name, popularity
FROM `nomadkaraoke.karaoke_decide.spotify_tracks`
WHERE popularity >= 80
ORDER BY popularity DESC
LIMIT 10
```

### spotify_albums

Album metadata including release information.

| Column | Type | Description |
|--------|------|-------------|
| `album_id` | STRING | Spotify album ID |
| `album_name` | STRING | Album title |
| `album_type` | STRING | "album", "single", "compilation" |
| `release_date` | STRING | Release date (YYYY, YYYY-MM, or YYYY-MM-DD) |
| `release_date_precision` | STRING | "year", "month", or "day" |
| `label` | STRING | Record label |
| `popularity` | INTEGER | Album popularity (0-100) |
| `total_tracks` | INTEGER | Number of tracks on album |

### spotify_artists

Artist metadata.

| Column | Type | Description |
|--------|------|-------------|
| `artist_id` | STRING | Spotify artist ID |
| `artist_name` | STRING | Artist name |
| `followers_total` | INTEGER | Total follower count |
| `popularity` | INTEGER | Artist popularity (0-100) |

### spotify_artist_genres

Maps artists to their genres. Artists can have multiple genres.

| Column | Type | Description |
|--------|------|-------------|
| `artist_id` | STRING | Spotify artist ID |
| `genre` | STRING | Genre name (768 unique genres) |

**Top 20 Genres by Track Count:**
| Genre | Track Count |
|-------|-------------|
| classical | 6.3M |
| classical piano | 3.8M |
| chamber music | 3.5M |
| opera | 3.0M |
| orchestra | 2.4M |
| jazz | 2.0M |
| lullaby | 1.7M |
| choral | 1.6M |
| requiem | 1.6M |
| big band | 1.3M |
| bhajan | 1.2M |
| trance | 1.1M |
| children's music | 1.1M |
| lo-fi | 1.1M |
| swing music | 1.0M |
| spoken word | 1.0M |
| christmas | 1.0M |
| progressive trance | 1.0M |
| minimal techno | 1.0M |
| reggae | 0.9M |

**Example Query - Find genres for an artist:**
```sql
SELECT g.genre
FROM `nomadkaraoke.karaoke_decide.spotify_artist_genres` g
JOIN `nomadkaraoke.karaoke_decide.spotify_artists` a ON g.artist_id = a.artist_id
WHERE a.artist_name = 'Taylor Swift'
```

### spotify_track_artists

Many-to-many mapping between tracks and artists (for collaborations).

| Column | Type | Description |
|--------|------|-------------|
| `track_id` | STRING | Spotify track ID |
| `artist_id` | STRING | Spotify artist ID |

---

## Audio Features Table

### spotify_audio_features

Spotify's audio analysis features for each track. All features are normalized 0-1 unless noted.

| Column | Type | Range | Description |
|--------|------|-------|-------------|
| `track_id` | STRING | - | Spotify track ID |
| `danceability` | FLOAT | 0-1 | How suitable for dancing (avg: 0.57) |
| `energy` | FLOAT | 0-1 | Intensity and activity (avg: 0.51) |
| `loudness` | FLOAT | dB | Overall loudness in decibels |
| `speechiness` | FLOAT | 0-1 | Presence of spoken words (avg: 0.14) |
| `acousticness` | FLOAT | 0-1 | Acoustic vs electronic (avg: 0.42) |
| `instrumentalness` | FLOAT | 0-1 | Predicts no vocals (avg: 0.32) |
| `liveness` | FLOAT | 0-1 | Presence of audience (avg: 0.20) |
| `valence` | FLOAT | 0-1 | Musical positivity/happiness (avg: 0.44) |
| `tempo` | FLOAT | BPM | Tempo in beats per minute (avg: 118) |
| `duration_ms` | INTEGER | ms | Track duration |
| `time_signature` | INTEGER | 3-7 | Time signature (beats per bar) |
| `key` | INTEGER | 0-11 | Musical key (0=C, 1=C#, 2=D, etc.) |
| `mode` | INTEGER | 0-1 | Major (1) or Minor (0) |

**Key Mapping:**
| Value | Key |
|-------|-----|
| 0 | C |
| 1 | C#/Db |
| 2 | D |
| 3 | D#/Eb |
| 4 | E |
| 5 | F |
| 6 | F#/Gb |
| 7 | G |
| 8 | G#/Ab |
| 9 | A |
| 10 | A#/Bb |
| 11 | B |

**Feature Descriptions:**

- **Danceability**: Based on tempo, rhythm stability, beat strength, regularity
- **Energy**: Based on dynamic range, loudness, timbre, onset rate, entropy
- **Valence**: Higher = happier/cheerful, Lower = sad/angry
- **Acousticness**: 1.0 = high confidence track is acoustic
- **Instrumentalness**: Values > 0.5 likely have no vocals
- **Liveness**: Values > 0.8 likely recorded live with audience
- **Speechiness**: > 0.66 = spoken word, 0.33-0.66 = music with speech, < 0.33 = music

**Example Query - Find upbeat dance tracks:**
```sql
SELECT t.title, t.artist_name, af.danceability, af.energy, af.valence, af.tempo
FROM `nomadkaraoke.karaoke_decide.spotify_tracks` t
JOIN `nomadkaraoke.karaoke_decide.spotify_audio_features` af ON t.spotify_id = af.track_id
WHERE af.danceability > 0.8
  AND af.energy > 0.7
  AND af.valence > 0.6
  AND t.popularity > 50
ORDER BY t.popularity DESC
LIMIT 20
```

---

## Audio Analysis Tables

### spotify_audio_analysis_tracks

Track-level summary from Spotify's audio analysis. Includes confidence scores for detected features.

| Column | Type | Description |
|--------|------|-------------|
| `spotify_id` | STRING | Spotify track ID |
| `duration` | FLOAT | Track duration in seconds |
| `tempo` | FLOAT | Overall tempo (BPM) |
| `tempo_confidence` | FLOAT | Confidence in tempo detection (0-1) |
| `time_signature` | INTEGER | Time signature (beats per bar) |
| `time_signature_confidence` | FLOAT | Confidence in time signature (0-1) |
| `key` | INTEGER | Musical key (0-11, see mapping above) |
| `key_confidence` | FLOAT | Confidence in key detection (0-1) |
| `mode` | INTEGER | Major (1) or Minor (0) |
| `mode_confidence` | FLOAT | Confidence in mode detection (0-1) |
| `loudness` | FLOAT | Overall loudness (dB) |
| `end_of_fade_in` | FLOAT | Time when fade-in ends (seconds) |
| `start_of_fade_out` | FLOAT | Time when fade-out starts (seconds) |
| `num_samples` | INTEGER | Number of audio samples |
| `analysis_sample_rate` | INTEGER | Sample rate used for analysis |
| `analyzer_version` | STRING | Version of Spotify's analyzer |
| `analysis_time` | FLOAT | Time taken to analyze (seconds) |

### spotify_audio_analysis_sections

Sections divide a track into distinct parts (verse, chorus, bridge, etc.). Each section has consistent musical properties.

| Column | Type | Description |
|--------|------|-------------|
| `spotify_id` | STRING | Spotify track ID |
| `section_index` | INTEGER | Section order (0-based) |
| `start` | FLOAT | Start time in seconds |
| `duration` | FLOAT | Section duration in seconds |
| `confidence` | FLOAT | Confidence in section boundary (0-1) |
| `loudness` | FLOAT | Section loudness (dB) |
| `tempo` | FLOAT | Section tempo (BPM) |
| `tempo_confidence` | FLOAT | Confidence in tempo (0-1) |
| `key` | INTEGER | Section key (0-11) |
| `key_confidence` | FLOAT | Confidence in key (0-1) |
| `mode` | INTEGER | Major (1) or Minor (0) |
| `mode_confidence` | FLOAT | Confidence in mode (0-1) |
| `time_signature` | INTEGER | Time signature |
| `time_signature_confidence` | FLOAT | Confidence in time signature (0-1) |

**Section Distribution:**
| Sections per Track | Count |
|-------------------|-------|
| 1-5 sections | 2.2M |
| 6-10 sections | 10.3M |
| 11-15 sections | 4.7M |
| 16-20 sections | 0.9M |
| 20+ sections | 0.4M |

**Example - Sections for "BIRDS OF A FEATHER" by Billie Eilish:**

| Section | Start | Duration | Loudness | Tempo | Key | Mode |
|---------|-------|----------|----------|-------|-----|------|
| 0 | 0.00s | 15.27s | -12.7 dB | 104.9 | D | Major |
| 1 | 15.27s | 21.72s | -11.4 dB | 105.0 | D | Major |
| 2 | 36.99s | 27.42s | -9.4 dB | 105.0 | D | Major |
| 3 | 64.41s | 11.42s | -8.4 dB | 105.2 | B | Minor |
| 4 | 75.83s | 21.15s | -6.9 dB | 104.8 | D | Major |
| 5 | 96.98s | 36.00s | -11.4 dB | 105.0 | E | Minor |
| 6 | 132.98s | 17.15s | -13.4 dB | 105.0 | B | Minor |
| 7 | 150.13s | 14.30s | -8.6 dB | 104.9 | B | Minor |
| 8 | 164.43s | 7.41s | -7.0 dB | 105.2 | A | Major |
| 9 | 171.84s | 17.71s | -9.2 dB | 105.0 | B | Minor |
| 10 | 189.55s | 12.57s | -14.9 dB | 104.9 | B | Minor |
| 11 | 202.12s | 8.25s | -13.9 dB | 105.1 | D | Major |

**Example Query - Get sections for a track:**
```sql
SELECT
  section_index,
  ROUND(start, 2) as start_sec,
  ROUND(duration, 2) as duration_sec,
  loudness,
  tempo,
  key,
  CASE mode WHEN 1 THEN 'Major' ELSE 'Minor' END as scale
FROM `nomadkaraoke.karaoke_decide.spotify_audio_analysis_sections`
WHERE spotify_id = '6dOtVTDdiauQNBQEDOtlAB'
ORDER BY section_index
```

---

## Common Join Patterns

### Get full track info with audio features
```sql
SELECT
  t.title,
  t.artist_name,
  t.popularity,
  af.danceability,
  af.energy,
  af.valence,
  af.tempo,
  af.key,
  CASE af.mode WHEN 1 THEN 'Major' ELSE 'Minor' END as scale
FROM `nomadkaraoke.karaoke_decide.spotify_tracks` t
JOIN `nomadkaraoke.karaoke_decide.spotify_audio_features` af
  ON t.spotify_id = af.track_id
WHERE t.popularity > 70
```

### Get tracks with their genres
```sql
SELECT DISTINCT
  t.title,
  t.artist_name,
  g.genre
FROM `nomadkaraoke.karaoke_decide.spotify_tracks` t
JOIN `nomadkaraoke.karaoke_decide.spotify_track_artists` ta
  ON t.spotify_id = ta.track_id
JOIN `nomadkaraoke.karaoke_decide.spotify_artist_genres` g
  ON ta.artist_id = g.artist_id
WHERE t.title = 'Bohemian Rhapsody'
```

### Get audio analysis with track metadata
```sql
SELECT
  t.title,
  t.artist_name,
  aat.tempo,
  aat.key,
  aat.time_signature,
  aat.loudness,
  aat.duration
FROM `nomadkaraoke.karaoke_decide.spotify_audio_analysis_tracks` aat
JOIN `nomadkaraoke.karaoke_decide.spotify_tracks` t
  ON aat.spotify_id = t.spotify_id
WHERE t.popularity > 80
```

### Find tracks in a specific key and tempo range (for karaoke compatibility)
```sql
SELECT
  t.title,
  t.artist_name,
  af.tempo,
  af.key,
  CASE af.mode WHEN 1 THEN 'Major' ELSE 'Minor' END as scale
FROM `nomadkaraoke.karaoke_decide.spotify_tracks` t
JOIN `nomadkaraoke.karaoke_decide.spotify_audio_features` af
  ON t.spotify_id = af.track_id
WHERE af.key = 0  -- C
  AND af.mode = 1  -- Major
  AND af.tempo BETWEEN 100 AND 130
  AND t.popularity > 60
ORDER BY t.popularity DESC
LIMIT 20
```

---

## ListenBrainz Tables

Built from the ListenBrainz statistics dump by `lb-refresh`. Every table has a
`stats_range` (or is all-time only). ListenBrainz ranges are **calendar periods**:

| `stats_range` | Period (example, export of 2026-09-15) |
|---------------|----------------------------------------|
| `all_time` | Everything |
| `year` / `half_yearly` / `quarter` / `month` / `week` | Last *completed* period (2025; Jan–Jun 2026; Apr–Jun 2026; Aug 2026; Sep 7–14) |
| `this_year` / `this_month` / `this_week` | Current period so far |

Exact bounds and user counts per range are in `lb_stats_ranges`. ListenBrainz recomputes
`all_time` less often than the other ranges (in the 2026-09-15 export it ran to 2026-07-27), so
use `this_year` / `half_yearly` for "popular now". MBIDs MusicBrainz has since
merged are already resolved to the current MBID (via `mb_*_redirects`). Listens that
ListenBrainz couldn't map to an MBID (~15-20%) are not included.

### lb_recording_popularity / lb_artist_popularity

| Column | Type | Description |
|--------|------|-------------|
| `stats_range` | STRING | See table above |
| `recording_mbid` / `artist_mbid` | STRING | MusicBrainz UUID |
| `total_listens` | INT64 | Sum of listens across users (from each user's top 1,000) |
| `listeners` | INT64 | Users with it in their top 1,000 for the range (better ranking signal than listens: one heavy listener can't dominate) |

Clustered by `(stats_range, <mbid>)`, so always filter on `stats_range`.

**Example Query - Most popular karaoke songs this year:**
```sql
SELECT k.Artist, k.Title, p.listeners, p.total_listens
FROM `nomadkaraoke.karaoke_decide.lb_recording_popularity` p
JOIN `nomadkaraoke.karaoke_decide.karaoke_recording_links` l USING (recording_mbid)
JOIN `nomadkaraoke.karaoke_decide.karaokenerds_raw` k ON k.Id = l.karaoke_id
WHERE p.stats_range = 'this_year'
ORDER BY p.listeners DESC
LIMIT 20
```

A song has many recording MBIDs (single, album, live, remaster); aggregate by
`mb_recordings.name_normalized` + artist when you need song-level popularity.

### lb_user_artist_listens

Each ListenBrainz user's all-time top artists (up to 1,000). `user_id` is ListenBrainz's
numeric id; no user names are stored. Input for "listeners of X also like Y": a fresher,
MBID-native complement to `mlhd_artist_similarity`.

| Column | Type | Description |
|--------|------|-------------|
| `user_id` | INT64 | ListenBrainz user id |
| `artist_mbid` | STRING | MusicBrainz UUID |
| `listen_count` | INT64 | That user's all-time listens of the artist |

### lb_stats_ranges

| Column | Type | Description |
|--------|------|-------------|
| `entity` | STRING | `artists` or `recordings` |
| `stats_range` | STRING | Range name |
| `users` | INT64 | Users with stats for this range (denominator for listener share) |
| `from_ts` / `to_ts` | TIMESTAMP | Period covered |

---

## MLHD+ Similarity Data

### mlhd_artist_similarity

Artist similarity pairs derived from Music Listening Histories Dataset (583K Last.fm users). Based on co-occurrence: artists that appear together in listening histories are considered similar.

| Column | Type | Description |
|--------|------|-------------|
| `artist_mbid_0` | STRING | First artist MusicBrainz UUID |
| `artist_mbid_1` | STRING | Second artist MusicBrainz UUID |
| `similarity_score` | FLOAT64 | Similarity score (higher = more similar) |

**Stats:** 1,505,697 artist pairs

**Example Query - Find similar artists:**
```sql
SELECT
    s.artist_mbid_1 as similar_artist_mbid,
    a.name as similar_artist_name,
    s.similarity_score
FROM `nomadkaraoke.karaoke_decide.mlhd_artist_similarity` s
JOIN `nomadkaraoke.karaoke_decide.mb_artists` a
    ON s.artist_mbid_1 = a.artist_mbid
WHERE s.artist_mbid_0 = '084308bd-1654-436f-ba03-df6697104e19'  -- Green Day
ORDER BY s.similarity_score DESC
LIMIT 10
```

---

## Karaoke Catalog

### karaokenerds_raw

Full karaoke song catalog from KaraokeNerds.com.
Daily automated refresh via Cloud Function `kn-data-sync`.

| Column | Type | Description |
|--------|------|-------------|
| `Id` | INT64 | Unique song ID |
| `Artist` | STRING | Artist name |
| `Title` | STRING | Song title |
| `Brand` | STRING | Karaoke brand (Sunfly, Zoom, etc.) |
| `DiscId` | STRING | Disc identifier |
| `TrackNo` | INT64 | Track number on disc |

**Stats:** 281,007 songs

**Example Query - Search karaoke songs:**
```sql
SELECT Id, Artist, Title, Brand
FROM `nomadkaraoke.karaoke_decide.karaokenerds_raw`
WHERE LOWER(Artist) LIKE '%queen%'
ORDER BY Title
LIMIT 20
```

**Example Query - Get karaoke songs with MB recording links:**
```sql
SELECT
    k.Artist,
    k.Title,
    k.Brand,
    krl.recording_mbid,
    krl.match_confidence
FROM `nomadkaraoke.karaoke_decide.karaokenerds_raw` k
LEFT JOIN `nomadkaraoke.karaoke_decide.karaoke_recording_links` krl
    ON k.Id = krl.karaoke_id
WHERE LOWER(k.Artist) = 'queen'
ORDER BY k.Title
```

### karaokenerds_community

Community karaoke tracks from KaraokeNerds with YouTube URLs and brand codes.
Daily automated refresh via Cloud Function `kn-data-sync`.

| Column | Type | Description |
|--------|------|-------------|
| `Artist` | STRING | Artist name |
| `Title` | STRING | Song title |
| `Brand` | STRING | Single community brand code (e.g., "NOMAD", "WTF") |
| `Watch` | STRING | YouTube short URL (youtu.be) |
| `Created` | STRING | Creation date (ISO 8601, nullable) |
| `Id` | INT64 | Always 0 (not a real identifier) |

**Stats:** 58,825 tracks from 157 unique brands

**Example Query - Find community tracks for a song:**
```sql
SELECT Artist, Title, Brand, Watch
FROM `nomadkaraoke.karaoke_decide.karaokenerds_community`
WHERE LOWER(Artist) LIKE '%queen%' AND LOWER(Title) LIKE '%bohemian%'
```

---

## Divebar Community Catalog

### divebar_catalog

Indexed karaoke files from the [diveBar Karaoke Google Drive](https://drive.google.com/drive/folders/1zxnSZcE03gzy0YVGOdnTrEIi8It_3Wu8),
a community-maintained collection of 62 indie/DIY karaoke brands.
Daily automated refresh via Cloud Function `divebar-mirror`.

| Column | Type | Description |
|--------|------|-------------|
| `file_id` | STRING | Google Drive file ID |
| `brand` | STRING | Brand folder name (e.g., "WTF Karaoke Videos") |
| `brand_code` | STRING | Extracted brand code (e.g., "WTF", "NOMAD") |
| `artist` | STRING | Parsed artist name |
| `title` | STRING | Parsed song title |
| `disc_id` | STRING | Disc/track ID if present |
| `filename` | STRING | Original filename |
| `format` | STRING | File format (mp4, zip, cdg, mp3, etc.) |
| `subfolder` | STRING | Subfolder within brand (e.g., "CDG", "MP4") |
| `file_size` | INT64 | File size in bytes |
| `drive_path` | STRING | Full path within the Drive folder |
| `drive_md5` | STRING | MD5 checksum from Drive |
| `artist_normalized` | STRING | Lowercase, stripped for matching |
| `title_normalized` | STRING | Lowercase, stripped for matching |
| `synced_at` | TIMESTAMP | When this file was last synced |

**Stats:** 48,533 files from 62 brands

**Example Query - Search Divebar catalog:**
```sql
SELECT brand, artist, title, format, file_size
FROM `nomadkaraoke.karaoke_decide.divebar_catalog`
WHERE LOWER(CONCAT(COALESCE(artist, ''), ' ', COALESCE(title, '')))
    LIKE '%bohemian rhapsody%'
ORDER BY brand, title
```

**Example Query - Format distribution by brand:**
```sql
SELECT brand, format, COUNT(*) as file_count
FROM `nomadkaraoke.karaoke_decide.divebar_catalog`
GROUP BY brand, format
ORDER BY file_count DESC
LIMIT 20
```

### kn_divebar_xref

Cross-reference linking KaraokeNerds catalog entries to Divebar files.
Daily automated rebuild via Cloud Function `divebar-lookup`.

| Column | Type | Description |
|--------|------|-------------|
| `kn_id` | INT64 | KaraokeNerds song ID (FK to karaokenerds_raw.Id) |
| `divebar_file_id` | STRING | Drive file ID (FK to divebar_catalog.file_id) |
| `match_type` | STRING | 'exact' or 'brand_match' |
| `confidence` | FLOAT64 | Match confidence (0.0-1.0) |
| `matched_at` | TIMESTAMP | When this match was created |

**Stats:** 85,826 matches (17,124 unique KN songs ↔ 22,863 unique Divebar files)

**Example Query - Find Divebar versions of a KN song:**
```sql
SELECT k.Artist, k.Title, d.brand, d.format, d.file_size, x.match_type, x.confidence
FROM `nomadkaraoke.karaoke_decide.kn_divebar_xref` x
JOIN `nomadkaraoke.karaoke_decide.karaokenerds_raw` k ON x.kn_id = k.Id
JOIN `nomadkaraoke.karaoke_decide.divebar_catalog` d ON x.divebar_file_id = d.file_id
WHERE LOWER(k.Artist) = 'queen' AND LOWER(k.Title) = 'bohemian rhapsody'
```

## Vocal range tables

Built by the `vocal_range` step of `mb-refresh` (see [VOCAL-RANGE.md](VOCAL-RANGE.md)). Pitches are
float MIDI note numbers. All columns NULLABLE.

### song_vocal_range_sources
One row per (song, source) before merging. `song_key`, `source` (`gen_measured|pool_measured|nomad_measured|ultrastar|gemini`),
`source_id`, `artist`, `title`, `low_midi`, `high_midi`, `p10`, `p50`, `p90`, `octave_confidence`,
`lead_part`, `weight_s` (voiced seconds), `pop_rank`, `confidence`, `loaded_at`.

### song_vocal_range
Merged winner per `song_key` (source precedence gen_measured > pool_measured > nomad_measured > ultrastar > gemini):
`low_midi`, `high_midi`, `p10`, `p50`, `p90`, `tier` (`measured|notes|estimated`), `source`,
`octave_confidence`, `is_duet`, `n_sources`, `confidence`, and the Phase 4 crowd counts
`crowd_comfortable`, `crowd_too_low`, `crowd_too_high`: the Firestore `song_crowd_stats` key-answer totals
(right / too low / too high) when at least 5 singers (`CROWD_MIN_SINGERS`) answered, else NULL (NULL for
every song if that week's Firestore read failed; one WARNING).

### artist_vocal_range
Per `artist_key`: `low_midi`, `high_midi`, `p10`, `p50`, `p90`, `basis`, `confidence`. Used as the
`rough` fallback for songs without their own range.

Also exported as TSVs under `gs://nomadkaraoke-musicbrainz-data/vocal-range/runs/<run>/` (pointer: `vocal-range/latest.json`) and surfaced as `vr_*`
columns in `catalog.db` (schema 2) and `offline.db` (plus its `artist_vocal_range` table).

## Voice pool tables

Written by the Phase 3d voice-pool jobs (runbook: [VOICE-POOL.md](VOICE-POOL.md)). Both tables are
created on first write (WRITE_APPEND). All columns NULLABLE.

### voice_pool_songs
One row per song added to the shared pool by `voice-pool-select` (appended per selection run):
`song_key`, `pool_id` (`sha1(song_key)[:16]`, the Firestore `voice_pool_fetch` doc id), `artist`,
`title`, `source` (`shared|andrew_sheet|personal`), `stratum`, `spotify_id`, `duration_ms`,
`video_id` (best embeddable community version), `brand_code`, `selection_run`, `added_at`.

### song_voice_analysis
Per-song vocal markers from `voice-pool-analyse`, the source of record for voice.db. Readers take
the latest row per `(song_key, analysis_version)`. Pitches are float MIDI note numbers.
- Identity: `song_key`, `pool_id`, `analysis_version`, `analysed_at`.
- Range: `low`, `high`, `p10`, `p50`, `p90`, `voiced_s`, `secs_above` / `secs_below` (JSON
  `{"<midi>": seconds}`).
- Register: `octave_split_male`, `octave_split_female`, `section_jump`.
- Held notes: `sustained_high_count`, `sustained_high_s`, `longest_held_s`, `high_loudness_db`.
- Density and phrasing: `syllables_per_s`, `density_source` (`ultrastar|onsets`),
  `longest_phrase_s`, `intro_s`.
- From Spotify: `key`, `mode`, `key_changes`, `energy`, `valence`, `duration_ms`.

The same whole-song ranges are written as `pool_measured` CSVs
(`gs://nomadkaraoke-musicbrainz-data/vocal-range/pool_measured/<run>/part-*.csv`) for the vocal
range merge above.

---

## ETL Pipelines

Daily automated data pipelines running as Cloud Functions in the `nomadkaraoke` GCP project:

| Pipeline | Cloud Function | Schedule | Data Flow |
|----------|---------------|----------|-----------|
| KN Full Catalog | `kn-data-sync` (mode=full) | Daily 4:30 AM ET | KN API → GCS archive → BigQuery `karaokenerds_raw` |
| KN Community | `kn-data-sync` (mode=community) | Daily 3:05 AM ET | KN API → GCS archive → BigQuery `karaokenerds_community` |
| Divebar Mirror | `divebar-mirror` | Daily 2:00 AM ET | Google Drive API → BigQuery `divebar_catalog` |
| Cross-Reference | `divebar-lookup` (xref_rebuild) | Daily 6:00 AM ET | BigQuery join → `kn_divebar_xref` |

**GCS Archives:**
- KN exports: `gs://nomadkaraoke-kn-data/{full,community}/` (date-stamped + latest pointer, 1-year retention)
- Legacy KN exports (DECOMMISSIONED 2026-09-03): were at `gs://projectbread-karaokay.appspot.com/karaokenerds-data/`; the old daily Cloud Functions are paused and the 3yr of historical snapshots are archived at `gs://nomadkaraoke-karaokehunt-archive/karaokenerds-data/`. The live pipeline is `gs://nomadkaraoke-kn-data/` + the BigQuery tables above.

**API Key:** KaraokeNerds API key stored in Secret Manager as `karaokenerds-api-key`

**Infrastructure:** All pipelines are Pulumi-managed in `karaoke-gen/infrastructure/`

**Dump refresh jobs** (Cloud Run Jobs, Pulumi-managed in this repo's `infrastructure/`; failures log an ERROR the gen error monitor picks up):

| Job | Schedule | Data Flow |
|-----|----------|-----------|
| `mb-refresh` | Sun 10:00 UTC | MusicBrainz full dump → `musicbrainz_staging` → `mb_*`, `karaoke_recording_links` |
| `vocal-range-gen` | on demand | gen vocals stems -> pyin -> `gs://.../vocal-range/gen_measured/` (read by the `mb-refresh` vocal_range step) |
| `voice-pool-select` / `voice-pool-fetch` (hourly, created paused) / `voice-pool-analyse` | see [VOICE-POOL.md](VOICE-POOL.md) | catalog → pool → flacfetch → gen GPU separation → markers → `voice_pool_songs`, `song_voice_analysis`, `vocal-range/pool_measured/`, `voice/latest.json` |
| `lb-refresh` | Mon + Thu 11:00 UTC (runs only for a new export) | ListenBrainz statistics dump → `listenbrainz_staging` → `lb_*` |

---

## Feature Ideas

This data enables many karaoke-related features:

### Song Recommendations
- **Similar songs**: Match by tempo, key, energy, danceability
- **Mood-based playlists**: Use valence for happy/sad songs
- **Genre exploration**: Suggest songs from related genres

### Vocal Difficulty
- **Vocal range indicators**: Use key + sections for range estimation
- **Song structure complexity**: Number of sections, key changes
- **Tempo difficulty**: Fast tempo = harder lyrics

### Karaoke Performance
- **Key transposition suggestions**: Based on user's preferred vocal range
- **Section timestamps**: Mark verse/chorus for practice
- **Energy mapping**: Highlight high-energy sections

### Discovery
- **Find songs by audio characteristics**: "Songs like X but in key of Y"
- **Acoustic versions**: High acousticness, low energy
- **Party songs**: High danceability + energy + valence

---

## Data Quality Notes

1. **Popularity scores** are point-in-time snapshots from July 2025
2. **Audio analysis** covers 33.5M tracks (~13% of all Spotify tracks) - these are tracks that had audio analysis data in the source dataset
3. **Genre data** is at artist level, not track level
4. **Some tracks** may have missing audio features (null values)
5. **Confidence scores** in audio analysis indicate reliability of detection

## Data Backup

Raw torrent data is archived in GCS for future re-processing if needed:
- **Location:** `gs://nomadkaraoke-raw-archives/spotify-audio-analysis-2025-07/`
- **Size:** 6.97 TiB (484 .zst files)
- **Storage class:** Archive (~$7/month)
