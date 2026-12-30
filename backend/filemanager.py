"""File manager - directory listing, audio metadata reading, and batch rename."""

import base64
import os
import re
import subprocess

from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3
from mutagen.mp4 import MP4
from mutagen.oggopus import OggOpus

from .metadata import Metadata, embed_metadata

AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".opus"}
AUDIO_TYPES = {".flac": "audio/flac", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".opus": "audio/ogg"}


def playable_path(path: str, root: str) -> str | None:
    """The real path of an audio file inside root, or None."""
    if not path:
        return None
    try:
        real = os.path.realpath(path)
        inside = real.startswith(os.path.join(os.path.realpath(root), ""))
        if inside and os.path.splitext(real)[1].lower() in AUDIO_EXTS and os.path.isfile(real):
            return real
    except (OSError, ValueError):
        pass
    return None


# Folders of a system or a sync tool, in lower case. Other names can start with a dot, such as ".38 Special".
SYSTEM_DIRS = frozenset(
    ".trash .trashes .recycle .recycle.bin .spotlight-v100 .fseventsd .temporaryitems "
    ".documentrevisions-v100 .appledouble .@__thumb .snapshot .snapshots .zfs .git .cache "
    ".stfolder .stversions .sync .dropbox.cache".split())


def is_hidden_dir(name: str) -> bool:
    """A temporary folder of a download or a known system folder."""
    name = name.lower()
    return name.startswith((".download-", ".trash-")) or name in SYSTEM_DIRS


def remove_empty_dirs(folder: str, root: str, levels: int = -1):
    """Remove a folder and its parents while they are empty and strictly inside root. -1: no limit of levels."""
    root = os.path.join(os.path.abspath(root), "")
    folder = os.path.abspath(folder)
    while levels and folder.startswith(root):
        try:
            os.rmdir(folder)
        except OSError:
            return
        folder = os.path.dirname(folder)
        levels -= 1


class FolderBusy(Exception):
    """A download writes into the folder."""


def _album(path: str, root: str) -> tuple[str, list, list, list] | None:
    """The real path, songs, other files and subfolders of a folder that can be deleted as an album."""
    try:
        given = path.rstrip(os.sep)
        # A link with "/" or "/." behind it would pass as its target.
        if os.path.basename(given) in ("", ".", "..") or os.path.islink(given):
            return None
        real, real_root = os.path.realpath(path), os.path.realpath(root)
        if not real.startswith(os.path.join(real_root, "")):
            return None
        if any(map(is_hidden_dir, os.path.relpath(real, real_root).split(os.sep))):
            return None
        songs, others, folders = [], [], []
        with os.scandir(real) as entries:
            for entry in entries:
                if entry.is_dir():
                    folders.append(entry.name)
                elif os.path.splitext(entry.name)[1].lower() in AUDIO_EXTS:
                    songs.append(entry.name)
                else:
                    others.append(entry.name)
    except (OSError, ValueError):
        return None
    return (real, sorted(songs), sorted(others), folders) if songs else None


def album_info(path: str, root: str) -> dict | None:
    """What the deletion of an album folder removes, or None if the folder is not one."""
    album = _album(path, root)
    if not album:
        return None
    real, songs, others, folders = album
    name = " / ".join(os.path.relpath(real, os.path.realpath(root)).split(os.sep))
    return {"path": real, "name": name, "songs": songs, "others": others, "folders": len(folders)}


def delete_album(path: str, root: str, files: list[str]) -> dict | None:
    """Delete these files (names) of an album folder. Never the subfolders: an artist folder can have loose songs.

    A file that came after the user saw the list stays.
    """
    album = _album(path, root)
    if not album:
        return None
    real, songs, others, folders = album
    if any(name.startswith(".download-") for name in folders):
        raise FolderBusy
    result = {"songs": 0, "others": 0, "errors": [], "folder_removed": False,
              "kept": len(set(songs).difference(files))}
    for kind, names in (("songs", songs), ("others", others)):
        for name in filter(set(files).__contains__, names):
            file = os.path.join(real, name)
            try:
                os.remove(file)
                result[kind] += 1
            except OSError as e:
                result["errors"].append({"path": file, "error": str(e)})
    remove_empty_dirs(real, os.path.realpath(root))
    result["folder_removed"] = not os.path.exists(real)
    return result


def list_directory(dir_path: str) -> list[dict]:
    """List contents of a directory recursively."""
    if not os.path.isdir(dir_path):
        raise FileNotFoundError(f"Directory not found: {dir_path}")

    result = []
    for entry in sorted(os.scandir(dir_path), key=lambda e: e.name):
        info = {
            "name": entry.name,
            "path": entry.path,
            "is_dir": entry.is_dir(),
            "size": entry.stat().st_size if not entry.is_dir() else 0,
        }
        if entry.is_dir():
            try:
                info["children"] = list_directory(entry.path)
            except PermissionError:
                info["children"] = []
        result.append(info)
    return result


def list_audio_files(dir_path: str) -> list[dict]:
    """Walk a directory and return all audio files."""
    if not os.path.isdir(dir_path):
        raise FileNotFoundError(f"Directory not found: {dir_path}")

    result = []
    for root, dirs, files in os.walk(dir_path):
        dirs[:] = sorted((d for d in dirs if not is_hidden_dir(d)), key=str.lower)
        for name in sorted(files):
            ext = os.path.splitext(name)[1].lower()
            if ext in AUDIO_EXTS:
                fp = os.path.join(root, name)
                result.append({
                    "name": name,
                    "path": fp,
                    "is_dir": False,
                    "size": os.path.getsize(fp),
                })
    return result


def search_audio_files(dir_path: str, query: str = "", metadata_filters: dict | None = None) -> list[dict]:
    """Search audio files by filename and metadata fields.

    Supported metadata filter keys: title, artist, album, album_artist, year.
    """
    if not os.path.isdir(dir_path):
        raise FileNotFoundError(f"Directory not found: {dir_path}")

    q = (query or "").strip().lower()
    raw_filters = metadata_filters or {}
    filters = {
        k: str(v).strip().lower()
        for k, v in raw_filters.items()
        if v is not None and str(v).strip()
    }

    def _meta_search_map(meta: dict) -> dict[str, str]:
        return {
            "title": str(meta.get("title", "") or "").lower(),
            "artist": str(meta.get("artist", "") or "").lower(),
            "album": str(meta.get("album", "") or "").lower(),
            "album_artist": str(meta.get("album_artist", "") or "").lower(),
            "year": str(meta.get("year", "") or "").lower(),
            "track_number": str(meta.get("track_number", "") or "").lower(),
            "disc_number": str(meta.get("disc_number", "") or "").lower(),
        }

    needs_metadata = bool(q or filters)
    results = []
    for root, dirs, files in os.walk(dir_path):
        dirs[:] = sorted((d for d in dirs if not is_hidden_dir(d)), key=str.lower)
        for name in sorted(files):
            ext = os.path.splitext(name)[1].lower()
            if ext not in AUDIO_EXTS:
                continue

            fp = os.path.join(root, name)
            meta = _empty_meta()
            meta_map = {}
            if needs_metadata:
                try:
                    meta = read_audio_metadata(fp)
                except Exception:
                    meta = _empty_meta()
                meta_map = _meta_search_map(meta)

            matched_fields = []
            if q:
                if q in name.lower():
                    matched_fields.append("name")
                for field, value in meta_map.items():
                    if value and q in value:
                        matched_fields.append(field)
                if not matched_fields:
                    continue

            filter_failed = False
            for key, value in filters.items():
                if value not in meta_map.get(key, ""):
                    filter_failed = True
                    break
            if filter_failed:
                continue

            results.append({
                "name": name,
                "path": fp,
                "is_dir": False,
                "size": os.path.getsize(fp),
                "metadata": meta,
                "matched_fields": matched_fields,
            })
    return results


def read_audio_metadata(filepath: str) -> dict:
    """Read metadata from an audio file (FLAC, Opus, MP3, M4A)."""
    if not os.path.isfile(filepath):
        raise FileNotFoundError(f"File not found: {filepath}")

    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".flac":
        return _read_vorbis(FLAC(filepath))
    elif ext == ".opus":
        return _read_vorbis(OggOpus(filepath))
    elif ext == ".mp3":
        return _read_mp3(filepath)
    elif ext == ".m4a":
        return _read_m4a(filepath)
    else:
        raise ValueError(f"Unsupported format: {ext}")


def read_cover(filepath: str) -> tuple[bytes, str] | None:
    """The embedded cover and its image type: JPEG, PNG or WebP."""
    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".flac":
        pictures = FLAC(filepath).pictures
    elif ext == ".opus":
        blocks = (OggOpus(filepath).tags or {}).get("metadata_block_picture", [])
        pictures = [Picture(base64.b64decode(block)) for block in blocks]
    elif ext == ".mp3":
        pictures = ID3(filepath).getall("APIC")
    elif ext == ".m4a":
        pictures = (MP4(filepath).tags or {}).get("covr", [])
    else:
        return None
    # Type 3 is the front cover. An MP4 cover is the bytes themselves and has no type.
    for picture in sorted(pictures, key=lambda p: getattr(p, "type", 3) != 3):
        data = bytes(getattr(picture, "data", picture))
        if data.startswith(b"\xff\xd8\xff"):
            return data, "image/jpeg"
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return data, "image/png"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return data, "image/webp"
    return None


def _read_vorbis(f: FLAC | OggOpus) -> dict:
    tags = f.tags or {}
    return {
        "title": _first(tags, "title"),
        "artist": _first(tags, "artist"),
        "album": _first(tags, "album"),
        "album_artist": _first(tags, "albumartist"),
        "track_number": _int_val(_first(tags, "tracknumber")),
        "disc_number": _int_val(_first(tags, "discnumber")),
        "year": _first(tags, "date") or _first(tags, "year"),
    }


def _read_mp3(fp: str) -> dict:
    try:
        tags = ID3(fp)
    except Exception:
        return _empty_meta()

    def _text(key):
        frames = tags.getall(key)
        return str(frames[0]) if frames else ""

    track_str = _text("TRCK")
    disc_str = _text("TPOS")
    return {
        "title": _text("TIT2"),
        "artist": _text("TPE1"),
        "album": _text("TALB"),
        "album_artist": _text("TPE2"),
        "track_number": _int_val(track_str.split("/")[0] if track_str else ""),
        "disc_number": _int_val(disc_str.split("/")[0] if disc_str else ""),
        "year": _text("TDRC"),
    }


def _read_m4a(fp: str) -> dict:
    try:
        f = MP4(fp)
        tags = f.tags or {}
    except Exception:
        return _empty_meta()

    def _str(key):
        v = tags.get(key)
        return str(v[0]) if v else ""

    def _trkn(key):
        v = tags.get(key)
        return v[0][0] if v and v[0] else 0

    return {
        "title": _str("\xa9nam"),
        "artist": _str("\xa9ART"),
        "album": _str("\xa9alb"),
        "album_artist": _str("aART"),
        "track_number": _trkn("trkn"),
        "disc_number": _trkn("disk"),
        "year": _str("\xa9day"),
    }


def generate_filename(metadata: dict, fmt: str, ext: str) -> str:
    """Build a filename from metadata and format template.
    Supported tokens: {title}, {artist}, {album}, {album_artist}, {year}, {date}, {track}, {disc}
    """
    result = fmt
    year = (metadata.get("year") or "")[:4]
    result = result.replace("{title}", _sanitize(metadata.get("title", "")))
    result = result.replace("{artist}", _sanitize(metadata.get("artist", "")))
    result = result.replace("{album}", _sanitize(metadata.get("album", "")))
    result = result.replace("{album_artist}", _sanitize(metadata.get("album_artist", "")))
    result = result.replace("{year}", _sanitize(year))
    result = result.replace("{date}", _sanitize(metadata.get("year", "")))

    tn = metadata.get("track_number", 0)
    result = result.replace("{track}", f"{tn:02d}" if tn else "")

    dn = metadata.get("disc_number", 0)
    result = result.replace("{disc}", str(dn) if dn else "")

    result = " ".join(result.split()).strip(" -._")
    if not result:
        return ""
    return result + ext


def preview_rename(files: list[str], fmt: str) -> list[dict]:
    """Preview what files would be renamed to."""
    previews = []
    for fp in files:
        preview = {"old_path": fp, "old_name": os.path.basename(fp),
                    "new_name": "", "new_path": "", "error": "", "metadata": {}}
        try:
            meta = read_audio_metadata(fp)
            preview["metadata"] = meta
            ext = os.path.splitext(fp)[1]
            new_name = generate_filename(meta, fmt, ext)
            if not new_name:
                preview["error"] = "Could not generate filename (missing metadata)"
            else:
                preview["new_name"] = new_name
                preview["new_path"] = os.path.join(os.path.dirname(fp), new_name)
        except Exception as e:
            preview["error"] = str(e)
        previews.append(preview)
    return previews


def rename_files(files: list[str], fmt: str) -> list[dict]:
    """Rename files according to a format template."""
    results = []
    for fp in files:
        result = {"old_path": fp, "new_path": "", "success": False, "error": ""}
        try:
            meta = read_audio_metadata(fp)
            ext = os.path.splitext(fp)[1]
            new_name = generate_filename(meta, fmt, ext)
            if not new_name:
                result["error"] = "Could not generate filename (missing metadata)"
                results.append(result)
                continue
            new_path = os.path.join(os.path.dirname(fp), new_name)
            result["new_path"] = new_path
            if new_path != fp and os.path.exists(new_path):
                result["error"] = "File already exists"
                results.append(result)
                continue
            if new_path != fp:
                os.rename(fp, new_path)

            # Rebuild embedded tags from the rename template. This prevents
            # the filename and media tags from diverging in players/libraries.
            updated_meta = _derive_metadata_updates(meta, fmt, new_name, ext)
            result["success"] = True
            try:
                embed_metadata(new_path, Metadata(
                    title=updated_meta.get("title", ""),
                    artist=updated_meta.get("artist", ""),
                    album=updated_meta.get("album", ""),
                    album_artist=updated_meta.get("album_artist", ""),
                    date=updated_meta.get("year", ""),
                    track_number=updated_meta.get("track_number", 0),
                    disc_number=updated_meta.get("disc_number", 0),
                ))
                result["tags"] = {k: updated_meta.get(k, "") for k in ("title", "artist", "album")}
            except Exception as e:
                result["error"] = f"Renamed successfully, but metadata update failed: {e}"
        except Exception as e:
            result["error"] = str(e)
        results.append(result)
    return results


def get_file_sizes(files: list[str]) -> dict[str, int]:
    """Get sizes for a list of files."""
    return {fp: os.path.getsize(fp) for fp in files if os.path.isfile(fp)}


def delete_files(files: list[str], root: str = "") -> list[dict]:
    """Delete audio files. Returns list of {path, success, error}. Inside root, empty folders go too."""
    results = []
    for fp in files:
        result = {"path": fp, "success": False, "error": ""}
        try:
            if not os.path.isfile(fp):
                result["error"] = "File not found"
            elif os.path.splitext(fp)[1].lower() not in AUDIO_EXTS:
                result["error"] = "Not an audio file"
            else:
                os.remove(fp)
                result["success"] = True
                if root:
                    remove_empty_dirs(os.path.realpath(os.path.dirname(fp)), os.path.realpath(root))
        except Exception as e:
            result["error"] = str(e)
        results.append(result)
    return results


# ── Helpers ──────────────────────────────────────────────────

def _first(tags, key: str) -> str:
    v = tags.get(key) or tags.get(key.upper())
    if isinstance(v, list):
        return str(v[0]) if v else ""
    return str(v) if v else ""


def _int_val(s: str) -> int:
    try:
        return int(s.split("/")[0]) if s else 0
    except (ValueError, IndexError):
        return 0


def _sanitize(name: str) -> str:
    for c in '<>:"/\\|?*':
        name = name.replace(c, "")
    return name.strip()


def _derive_metadata_updates(meta: dict, fmt: str, new_name: str, ext: str) -> dict:
    """Extract template-defined metadata values from a generated filename."""
    updated = dict(meta)
    if not any(token in fmt for token in (
        "{title}", "{artist}", "{album}", "{album_artist}",
        "{year}", "{date}", "{track}", "{disc}",
    )):
        updated["title"] = os.path.splitext(new_name)[0].strip()
        return updated

    token_patterns = {
        "{title}": ("title", r".+?"),
        "{artist}": ("artist", r".+?"),
        "{album}": ("album", r".+?"),
        "{album_artist}": ("album_artist", r".+?"),
        "{year}": ("year", r"\d{4}"),
        "{date}": ("year", r"\d{4}(?:-\d{2}-\d{2})?"),
        "{track}": ("track_number", r"\d+"),
        "{disc}": ("disc_number", r"\d+"),
    }

    regex = "^"
    used_keys = set()
    for part in re.split(r"(\{(?:title|artist|album|album_artist|year|date|track|disc)\})", fmt):
        if part in token_patterns:
            key, pattern = token_patterns[part]
            if key not in used_keys:
                regex += f"(?P<{key}>{pattern})"
                used_keys.add(key)
            else:
                regex += pattern
        elif part:
            regex += re.escape(part)
    regex += re.escape(ext) + "$"

    try:
        match = re.match(regex, new_name, flags=re.IGNORECASE)
    except re.error:
        return updated
    if not match:
        return updated

    for key in ("title", "artist", "album", "album_artist", "year"):
        value = match.groupdict().get(key)
        if value:
            updated[key] = value.strip()
    track = match.groupdict().get("track_number")
    if track:
        updated["track_number"] = _int_val(track)
    disc = match.groupdict().get("disc_number")
    if disc:
        updated["disc_number"] = _int_val(disc)
    return updated


def _empty_meta() -> dict:
    return {"title": "", "artist": "", "album": "", "album_artist": "",
            "track_number": 0, "disc_number": 0, "year": ""}
