"""Attachment transfer using only the official Zotero Storage upload/download flow."""

from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from zotero_api import ZoteroError
from zotero_core import data, item_key


def safe_filename(name: str) -> str:
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1]
    leaf = re.sub(r'[^\w.\- ()]', "_", leaf).strip(". ")[:180] or "attachment.bin"
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", leaf.split(".")[0], re.I):
        leaf = "_" + leaf
    return leaf


def _validate_storage_leaf_name(name: str) -> str:
    if not name or name in {".", ".."} or "/" in name or "\\" in name or ":" in name:
        raise ZoteroError("Attachment filename is not a safe single file name.", "invalid_input")
    if any(ord(ch) < 32 for ch in name):
        raise ZoteroError("Attachment filename contains control characters.", "invalid_input")
    if re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", name.split(".")[0], re.I):
        raise ZoteroError("Attachment filename uses a reserved device name.", "invalid_input")
    return name


def _normalize_storage_root(raw_dir: str | Path) -> Path:
    path = Path(raw_dir).expanduser().resolve()
    if (path / "zotero.sqlite").exists() or ((path / "storage").is_dir() and path.name.lower() != "storage"):
        return path / "storage"
    return path


def _parse_js_pref_string(text: str, pref_name: str) -> str | None:
    pattern = re.compile(rf'user_pref\(\s*"{re.escape(pref_name)}"\s*,\s*("(?:[^"\\]|\\.)*")\s*\)\s*;')
    match = pattern.search(text)
    if not match:
        return None
    try:
        value = json.loads(match.group(1))
        return value if isinstance(value, str) else None
    except json.JSONDecodeError:
        return None


def _parse_js_pref_bool(text: str, pref_name: str) -> bool | None:
    pattern = re.compile(rf'user_pref\(\s*"{re.escape(pref_name)}"\s*,\s*(true|false)\s*\)\s*;')
    match = pattern.search(text)
    if not match:
        return None
    return match.group(1) == "true"


def _safe_home() -> Path | None:
    try:
        return Path.home()
    except RuntimeError:
        return None


def _scan_zotero_prefs() -> tuple[str | None, str | None]:
    profile_roots: list[Path] = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        profile_roots.append(Path(appdata) / "Zotero" / "Zotero" / "Profiles")
    home = _safe_home()
    if home is not None:
        profile_roots.append(home / "Library" / "Application Support" / "Zotero" / "Profiles")
        profile_roots.append(home / ".zotero" / "zotero")

    prefs_files: list[Path] = []
    for root in profile_roots:
        if root.is_dir():
            prefs_files.extend(p for p in root.glob("*/prefs.js") if p.is_file())

    prefs_files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    for prefs_path in prefs_files:
        try:
            text = prefs_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        protocol = _parse_js_pref_string(text, "extensions.zotero.sync.storage.protocol")
        use_data_dir = _parse_js_pref_bool(text, "extensions.zotero.useDataDir")
        data_dir = _parse_js_pref_string(text, "extensions.zotero.dataDir") if use_data_dir is not False else None
        if data_dir or protocol:
            return data_dir, protocol
    return None, None


def detect_local_storage(explicit_dir: str | None = None) -> dict:
    """Locate local Zotero Desktop storage/<KEY>/ root without touching zotero.sqlite."""
    prefs_data_dir, protocol = _scan_zotero_prefs()
    if explicit_dir:
        return {
            "storage_dir": str(_normalize_storage_root(explicit_dir)),
            "source": "argument",
            "desktop_storage_protocol": protocol,
        }
    env_dir = os.environ.get("ZOTERO_LOCAL_STORAGE_DIR") or os.environ.get("ZOTERO_DATA_DIR")
    if env_dir:
        return {
            "storage_dir": str(_normalize_storage_root(env_dir)),
            "source": "env",
            "desktop_storage_protocol": protocol,
        }
    if prefs_data_dir:
        return {
            "storage_dir": str(_normalize_storage_root(prefs_data_dir)),
            "source": "prefs.js",
            "desktop_storage_protocol": protocol,
        }
    home = _safe_home()
    if home is not None:
        default_data = home / "Zotero"
        if (default_data / "zotero.sqlite").exists() or (default_data / "storage").is_dir():
            return {
                "storage_dir": str((default_data / "storage").resolve()),
                "source": "default",
                "desktop_storage_protocol": protocol,
            }
    return {"storage_dir": None, "source": None, "desktop_storage_protocol": protocol}


def _write_local_storage_copy(
    source_path: Path, storage_dir: Path, key: str, filename: str, expected_md5: str, protocol: str | None
) -> dict:
    clean_key = item_key(key)
    leaf = _validate_storage_leaf_name(filename)
    storage_root = storage_dir.resolve()
    target_dir = (storage_root / clean_key).resolve()
    if not target_dir.is_relative_to(storage_root):
        raise ZoteroError("Resolved local storage path escapes storage root.", "invalid_input")
    dest = (target_dir / leaf).resolve()
    if dest.parent != target_dir:
        raise ZoteroError("Resolved attachment file path escapes attachment folder.", "invalid_input")

    target_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=target_dir, delete=False) as stream:
        temporary = Path(stream.name)
    try:
        shutil.copyfile(source_path, temporary)
        temporary.replace(dest)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise

    written_size = dest.stat().st_size
    written_md5 = file_hash(dest)
    if written_size != source_path.stat().st_size or written_md5 != expected_md5:
        raise ZoteroError("Local storage mirror failed byte/MD5 verification.", "verification_failed",
                          details={"path": str(dest), "expected_md5": expected_md5, "actual_md5": written_md5})
    return {
        "mirrored": True,
        "storage_dir": str(storage_root),
        "path": str(dest),
        "bytes": written_size,
        "md5": written_md5,
        "desktop_storage_protocol": protocol,
    }


def file_hash(path: Path) -> str:
    digest = hashlib.md5()  # Required by Zotero's official file storage protocol.
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class Files:
    def __init__(self, library):
        self.lib, self.api = library, library.api

    def download(self, key: str, out: str | None = None):
        record = self.api.item(item_key(key))
        d = data(record)
        if d.get("itemType") != "attachment":
            raise ZoteroError("Download needs an attachment key; use children to find it.", "wrong_item_type")
        if d.get("linkMode") in {"linked_file", "linked_url"}:
            raise ZoteroError("Linked files/URLs have no stored file in Zotero Storage.", "file_not_stored",
                              details={"linkMode": d.get("linkMode"), "url": d.get("url")})
        filename = safe_filename(d.get("filename") or (key + ".bin"))
        fingerprint = d.get("md5") or str(record.get("version", "current"))
        target = self.api.config.cache_dir / "files" / key / str(fingerprint) / filename
        if not target.exists() or (d.get("md5") and file_hash(target) != d["md5"]):
            try:
                response = self.api.request("GET", f"/items/{key}/file", raw=True)
            except ZoteroError as exc:
                if exc.code == "not_found":
                    raise ZoteroError("Attachment metadata exists, but the file is not available in Zotero Storage "
                                      "(it may be unsynced or stored only in WebDAV).", "file_not_synced") from exc
                raise
            if d.get("md5") and hashlib.md5(response.body).hexdigest() != d["md5"]:
                raise ZoteroError("Downloaded bytes do not match the attachment MD5; refresh metadata and retry.",
                                  "file_version_conflict")
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                stream.write(response.body)
                temporary = Path(stream.name)
            temporary.replace(target)
        if out:
            import shutil
            dest = Path(out).expanduser().resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest != target.resolve():
                shutil.copyfile(target, dest)
            target = dest
        return {"key": key, "path": str(target.resolve()), "filename": filename,
                "bytes": target.stat().st_size, "source": "zotero-storage/cache"}

    def mirror_local_storage(self, key: str, file: str, local_storage_dir: str | None = None):
        clean_key = item_key(key)
        path = Path(file).expanduser().resolve()
        if not path.is_file():
            raise ZoteroError("Attachment file does not exist.", "file_not_found")
        record = self.api.item(clean_key)
        d = data(record)
        if d.get("itemType") != "attachment":
            raise ZoteroError("sync-local-storage needs an attachment key; use children to find it.", "wrong_item_type")
        if d.get("linkMode") in {"linked_file", "linked_url"}:
            raise ZoteroError("Linked files/URLs do not use local Zotero storage folders.", "file_not_stored",
                              details={"linkMode": d.get("linkMode"), "url": d.get("url")})
        digest = file_hash(path)
        remote_md5 = d.get("md5")
        if remote_md5 and remote_md5 != digest:
            raise ZoteroError("Local file MD5 disagrees with the remote attachment metadata.", "file_version_conflict",
                              details={"expected_md5": remote_md5, "actual_md5": digest})
        storage_info = detect_local_storage(local_storage_dir)
        if not storage_info["storage_dir"]:
            raise ZoteroError("Could not locate local Zotero storage directory; pass --local-storage-dir.", "configuration")
        filename = _validate_storage_leaf_name(d.get("filename") or path.name)
        storage_root = Path(storage_info["storage_dir"])
        target = (storage_root / clean_key / filename).resolve()
        plan = {
            "attachment_key": clean_key,
            "file": str(path),
            "target": str(target),
            "md5": digest,
            "bytes": path.stat().st_size,
            "desktop_storage_protocol": storage_info["desktop_storage_protocol"],
        }

        def do_copy():
            return _write_local_storage_copy(
                path, storage_root, clean_key, filename, digest, storage_info["desktop_storage_protocol"]
            )

        return self.lib._write("sync-local-storage", plan, do_copy)

    def attach(
        self,
        parent: str | None,
        file: str | None = None,
        url: str | None = None,
        title=None,
        mirror_local: bool = False,
        local_storage_dir: str | None = None,
    ):
        if local_storage_dir:
            mirror_local = True
        if bool(file) == bool(url):
            raise ZoteroError("Choose exactly one of file or url.", "bad_arguments")
        if mirror_local and url:
            raise ZoteroError("--mirror-local applies to file uploads, not linked URLs.", "bad_arguments")
        if parent:
            parent_record = self.api.item(item_key(parent))
            if data(parent_record).get("itemType") in {"attachment", "annotation", "note"}:
                raise ZoteroError("Attachments need a bibliographic parent or no parent.", "wrong_item_type")
        if url:
            if urlsplit(url).scheme not in {"https", "http"}:
                raise ZoteroError("Attachment URL must use HTTP(S).", "bad_url")
            payload = self.api.template("attachment", linkMode="linked_url")
            payload.update({"title": title or url, "url": url, "linkMode": "linked_url"})
            if parent:
                payload["parentItem"] = parent
            for child in self.api.children(parent) if parent else []:
                if data(child).get("itemType") == "attachment" and data(child).get("url") == url:
                    return {"status": "unchanged", "attachment": child}
            return self.lib._write("attach-url", [payload], lambda: self.api.create([payload]))
        path = Path(file).expanduser().resolve()
        if not path.is_file():
            raise ZoteroError("Attachment file does not exist.", "file_not_found")
        storage_info = None
        if mirror_local:
            storage_info = detect_local_storage(local_storage_dir)
            if not storage_info["storage_dir"]:
                raise ZoteroError("Could not locate local Zotero storage directory; pass --local-storage-dir.", "configuration")
        digest = file_hash(path)
        for child in self.api.children(parent) if parent else []:
            if data(child).get("itemType") == "attachment" and data(child).get("md5") == digest:
                if not mirror_local:
                    return {"status": "unchanged", "attachment": child}
                existing_key = child["key"]
                existing_name = _validate_storage_leaf_name(data(child).get("filename") or path.name)
                storage_root = Path(storage_info["storage_dir"])
                if self.lib.dry_run:
                    return {
                        "status": "dry-run",
                        "operation": "attach-file",
                        "plan": {
                            "attachment": child,
                            "file": str(path),
                            "md5": digest,
                            "bytes": path.stat().st_size,
                            "local_storage_target": str((storage_root / existing_key / existing_name).resolve()),
                            "desktop_storage_protocol": storage_info["desktop_storage_protocol"],
                        },
                    }
                local_res = _write_local_storage_copy(
                    path, storage_root, existing_key, existing_name, digest, storage_info["desktop_storage_protocol"]
                )
                return {"status": "unchanged", "attachment": child, "local_storage": local_res}
        payload = self.api.template("attachment", linkMode="imported_file")
        payload.update({"linkMode": "imported_file", "title": title or path.name,
                        "contentType": mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                        "filename": path.name})
        if parent:
            payload["parentItem"] = parent
        plan = {"attachment": payload, "file": str(path), "md5": digest, "bytes": path.stat().st_size}
        if mirror_local:
            plan["local_storage_dir"] = storage_info["storage_dir"]
            plan["desktop_storage_protocol"] = storage_info["desktop_storage_protocol"]

        def upload():
            created = self.api.create([payload])[0]
            key = created["key"]
            uploaded = False
            try:
                form = {"md5": digest, "filename": path.name, "filesize": path.stat().st_size,
                        "mtime": int(path.stat().st_mtime * 1000)}
                headers = {"Content-Type": "application/x-www-form-urlencoded", "If-None-Match": "*"}
                auth = self.api.request("POST", f"/items/{key}/file", data=urlencode(form).encode(), headers=headers)
                if not auth.get("exists"):
                    if urlsplit(auth["url"]).scheme != "https":
                        raise ZoteroError("Zotero Storage upload URL must use HTTPS.", "invalid_response")
                    content = auth["prefix"].encode("utf-8") + path.read_bytes() + auth["suffix"].encode("utf-8")
                    # This signed URL comes from Zotero's upload authorization, and gets no Zotero credentials.
                    res = self.api.transport.request("POST", auth["url"], body=content,
                                                     headers={"Content-Type": auth["contentType"]})
                    if res.status != 201:
                        raise ZoteroError(f"Zotero Storage returned HTTP {res.status}.", "storage_upload_failed")
                    uploaded = True
                    self.api.request("POST", f"/items/{key}/file",
                                     data=urlencode({"upload": auth["uploadKey"]}).encode(), headers=headers)
                result = self.api.item(key)
                if data(result).get("md5") != digest:
                    raise ZoteroError("Upload completed but its MD5 could not be verified.", "verification_failed")
                return result
            except (ZoteroError, OSError, KeyError, TypeError, ValueError) as exc:
                raise ZoteroError(str(exc), "partial_write", details={"attachment_key": key,
                                  "storage_bytes_uploaded": uploaded, "cause": getattr(exc, "code", "upload_failed"),
                                  "details": getattr(exc, "details", None)}) from exc

        write_res = self.lib._write("attach-file", plan, upload)
        if mirror_local and write_res.get("status") == "executed":
            uploaded_record = write_res["result"]
            mirror_name = data(uploaded_record).get("filename") or path.name
            write_res["local_storage"] = _write_local_storage_copy(
                path, Path(storage_info["storage_dir"]), uploaded_record["key"], mirror_name, digest,
                storage_info["desktop_storage_protocol"],
            )
        return write_res
