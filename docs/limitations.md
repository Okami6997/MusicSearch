# Known limitations

## Services

- **Gateways:** lossless downloads depend on third-party gateways. A gateway can be slow, blocked or closed. The queue shows the reason for each source, and pauses a source that fails.
- **Amazon Music:** the search does not work at the moment, because Amazon removed a field from its public configuration. Links to tracks and albums work. Playlists do not open.
- **Deezer:** the search returns no tracks in regions where Deezer is closed. Playlists do not open.
- **Apple Music:** there is no download, because the tracks have DRM protection. The public API gives metadata and 30-second previews only. The application downloads the same song from another source, often from YouTube Music.
- **YouTube:** links to videos (also Shorts and live videos) and playlists open. Links to channels do not. A normal video keeps the title of the video, so the tags can contain words such as "Official Video". Links to YouTube Music give better tags.
- **Monochrome and slsknet.org:** the application recognises these links, but it cannot download from them.
- **Previews:** a result without its own preview gets the preview of the same song on Apple Music or Spotify. Some songs have none, and their preview button turns grey. The length must agree within 3 seconds, so many music videos have none. Amazon Music results have no length, so their preview buttons are always grey.

The search page names a service when all its searches failed.

## Audio quality

- YouTube and SoundCloud give compressed audio. The application keeps the original stream, and a conversion to FLAC cannot improve it.
- A conversion to MP3 can lose the cover art, if the application has no cover address for the track.

## Links to other services

For a link, the application searches the same track on Deezer, Spotify and Apple Music. It compares the tracks itself and prefers no link to a wrong link:

- An equal ISRC is always accepted.
- Without an ISRC, the title, version, language and guest artists must agree, the main artists must fit, and the length can differ by 3 seconds at most.
- If versions with different singers fit, no link is shown.

These rules are not perfect. For example, one singer can record a film song in several languages.

More details:

- YouTube Music shows as available without a link, because the application finds the song at the time of the download.
- A match on Deezer needs an ISRC in regions where the Deezer search is closed.
- Links to Tidal and Amazon Music appear only if you paste them.
- Amazon Music pages do not show the track length. The application finds no other links for these tracks, and cannot detect a preview or a wrong video by its length.
- A Qobuz link works only if Qobuz gives the track data.
- If Spotify does not answer, the application stops its requests for 5 minutes.
- Tidal and Amazon Music albums have no year, so their folder name has no year. If guest artists follow the album artist, the artist tag contains only the album artist. Compilations keep all names.
