"""Zipline v4.8+ tools for Hermes. No networking or credential reads at registration."""

import base64
import hashlib
import http.client
import io
import json
import mimetypes
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit
from uuid import uuid4

DEFAULT_TOKEN_ENV = "ZIPLINE_TOKEN"
MAX_INT = 2_147_483_647  # Zipline's signed 32-bit limit
MAX_RESPONSE = 4 * 1024 * 1024
CHUNK_SIZE = 64 * 1024
NO_CONTENT = object()
SEARCH_FIELDS = ["name", "originalName", "type", "tags", "id"]
FORMATS = ["random", "uuid", "date", "name", "gfycat", "random-words"]
SKILL_DESCRIPTION = "Use to share, view, download or organize files on Zipline."
FILES = "/api/user/files"
FOLDERS = "/api/user/folders"
MAX_SHEET = 50
MAX_IMAGE_BYTES = 32 * 1024 * 1024
MAX_IMAGE_PIXELS = 25_000_000


class ZiplineError(Exception):
    """Only construct with fixed, public messages (or a numeric HTTP status)."""

    def __init__(self, code, message, *, status=None):
        super().__init__(message)
        self.detail = {"code": code, "message": message}
        if status is not None:
            self.detail["status"] = status


@dataclass(frozen=True)
class Settings:
    endpoint: str
    public_domain: str | None
    token: str = field(repr=False)
    token_inode: tuple[int, int] | None = field(default=None, repr=False)


def _origin(value, *, allow_host=False):
    if not isinstance(value, str):
        raise ValueError
    if allow_host and "://" not in value:
        value = "https://" + value
    if not re.fullmatch(r"https://[a-zA-Z0-9.\[\]:-]+/?", value):
        raise ValueError
    parts = urlsplit(value)
    if not parts.hostname or parts.port == 0:
        raise ValueError
    return "https://" + parts.netloc


def _regular_file(path):
    # Nonblocking open prevents a FIFO path from hanging a worker before fstat.
    return open(path, "rb", opener=_open_nonblocking)


def _open_nonblocking(path, flags):
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def _regular_stat(file):
    info = os.fstat(file.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise ValueError
    return info


def _resolve(config, profile_home, environ):
    try:
        if not isinstance(config, dict):
            raise ValueError
        endpoint = _origin(config.get("endpoint"))
        domain = config.get("public_domain")
        domain = None if domain is None else _origin(domain, allow_host=True)
        token_file = config.get("token_file")
        if token_file is not None and not isinstance(token_file, str):
            raise ValueError
        token_env = config.get("token_env", DEFAULT_TOKEN_ENV)
        if not isinstance(token_env, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token_env):
            raise ValueError
    except ValueError:
        raise ZiplineError("config", "Invalid Zipline settings in config.yaml.") from None

    token_inode = None
    if token_file:
        try:
            path = Path(token_file).expanduser()
            with _regular_file(profile_home / path) as file:
                info = _regular_stat(file)
                token_inode = (info.st_dev, info.st_ino)
                token = file.read(4097)
            if len(token) > 4096:
                raise ValueError
            token = token.decode("ascii").strip()
        except (OSError, ValueError, RuntimeError):
            raise ZiplineError("credentials", "Could not read the configured Zipline token file.") from None
    else:
        token = environ.get(token_env, "").strip()
    if not re.fullmatch(r"[!-~]{1,4096}", token):
        raise ZiplineError("credentials", "Configure a raw Zipline API token using token_file or token_env.")
    return Settings(endpoint, domain, token, token_inode)


def _profile_settings():
    # Hermes owns YAML parsing and profile resolution; no package dependencies here.
    from hermes_cli.config import load_config_readonly
    from hermes_constants import get_hermes_home

    return _resolve(load_config_readonly().get("zipline", {}), get_hermes_home(), os.environ)


@contextmanager
def _response(settings, method, path, *, headers=None, body=None):
    target = urlsplit(settings.endpoint)
    try:
        conn = http.client.HTTPSConnection(target.hostname, target.port, timeout=60)
        try:
            conn.request(method, path, body=body, headers={
                "Authorization": settings.token,
                "Accept": "application/json",
                **(headers or {}),
            })
            with conn.getresponse() as response:
                status = response.status
                # Never read or echo an error body. http.client does not follow redirects.
                if not 200 <= status < 300:
                    raise ZiplineError("http", f"Zipline returned HTTP {status}.", status=status)
                yield response
        finally:
            conn.close()
    except (OSError, ValueError, http.client.HTTPException):
        raise ZiplineError("transport", "Zipline request failed. Check the listing before retrying a write.") from None


def _request(settings, method, path, *, headers=None, body=None):
    with _response(settings, method, path, headers=headers, body=body) as response:
        if response.status == 204:
            return NO_CONTENT
        raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE or response.length not in (None, 0):
            raise ZiplineError("response", "Zipline returned an oversized or incomplete response.")
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise ZiplineError("response", "Zipline did not return valid JSON.") from None


def _multipart(file, size, boundary, filename):
    safe_name = filename.replace("\\", "_").replace('"', r'\"')
    mime = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    prefix = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
        f"Content-Type: {mime}\r\n\r\n"
    ).encode("utf-8")
    suffix = f"\r\n--{boundary}--\r\n".encode("ascii")

    def chunks():
        yield prefix
        remaining = size
        while remaining:
            block = file.read(min(remaining, CHUNK_SIZE))
            if not block:
                raise OSError("Upload source shrank during transfer.")
            remaining -= len(block)
            yield block
        yield suffix

    return chunks(), len(prefix) + size + len(suffix)


def _header(value):
    if (not value or value.startswith(" ") or
            any(ord(c) < 32 or ord(c) == 127 or ord(c) > 255 for c in value)):
        raise ValueError
    return value


def _upload(settings, args):
    headers = {}
    domain = settings.public_domain
    try:
        if "domain" in args:
            domain = _origin(args["domain"], allow_host=True)
        if domain:
            headers["x-zipline-domain"] = urlsplit(domain).netloc
        for key in ("deletes_at", "password", "folder", "format"):
            if key in args:
                headers["x-zipline-" + key.replace("_", "-")] = _header(args[key])
    except ValueError:
        raise ZiplineError("arguments", "Invalid Zipline upload header value.") from None
    if "max_views" in args:
        headers["x-zipline-max-views"] = str(args["max_views"])
    if "original_name" in args:
        headers["x-zipline-original-name"] = str(args["original_name"]).lower()

    try:
        path = Path(args["path"]).expanduser()
        if not path.name or any(ord(c) < 32 or ord(c) == 127 for c in path.name):
            raise ValueError
        with _regular_file(path) as file:
            info = _regular_stat(file)
            if settings.token_inode == (info.st_dev, info.st_ino):
                raise ZiplineError("file", "The configured token file cannot be uploaded.")
            boundary = uuid4().hex
            body, length = _multipart(file, info.st_size, boundary, path.name)
            headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
            headers["Content-Length"] = str(length)
            result = _request(settings, "POST", "/api/upload", headers=headers, body=body)
    except (OSError, ValueError, RuntimeError):
        raise ZiplineError("file", "Could not open or encode the local upload file.") from None
    rows = result.get("files") if isinstance(result, dict) else None
    if not isinstance(rows, list) or not rows or not all(
        isinstance(row, dict) and all(isinstance(row.get(k), str) and row[k] for k in ("id", "type", "url"))
        for row in rows
    ):
        raise ZiplineError("response", "Zipline did not return an upload receipt. Check the listing before retrying.")
    return result


def _list(settings, args):
    query = {"page": args.get("page", 1), "perpage": args.get("perpage", 25)}
    for key in ("searchField", "searchQuery", "favorite"):
        if key in args:
            query[key] = str(args[key]).lower() if key == "favorite" else args[key]
    if "folder_id" in args:
        _segment(args["folder_id"])
        query["folder"] = args["folder_id"]
    result = _request(settings, "GET", FILES + "?" + urlencode(query))
    rows = result.get("page") if isinstance(result, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ZiplineError("response", "Zipline did not return a file page.")
    if settings.public_domain:
        for row in rows:
            url = row.get("url")
            if isinstance(url, str) and url.startswith("/") and not url.startswith("//"):
                row["url"] = settings.public_domain + url
    return result


def _segment(identifier):
    if (not identifier or identifier in (".", "..") or "/" in identifier or "\\" in identifier
            or any(ord(char) < 32 or ord(char) == 127 for char in identifier)):
        raise ZiplineError("arguments", "Use an exact Zipline ID, not a path or URL.")
    return quote(identifier, safe="")


def _receipt(row, expected_id=None):
    if (not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]
            or (expected_id is not None and row["id"] != expected_id)):
        raise ZiplineError("response", "Zipline did not confirm the requested item. Check the listing.")
    return row


def _file(settings, file_id):
    # The server also accepts short names on this route. Never turn one into a mutation target.
    return _receipt(_request(settings, "GET", FILES + "/" + _segment(file_id)), file_id)


def _delete(settings, args):
    file_id = args["id"]
    path = FILES + "/" + _segment(file_id)
    _file(settings, file_id)
    result = _request(settings, "DELETE", path)
    if result is not NO_CONTENT:
        _receipt(result, file_id)
    return {"deleted": True, "id": file_id}


def _json_request(settings, method, path, payload):
    return _request(settings, method, path, headers={"Content-Type": "application/json"},
                    body=json.dumps(payload, allow_nan=False).encode("utf-8"))


def _file_update(settings, args):
    file_id = args["id"]
    payload = {key: value for key, value in args.items() if key != "id"}
    if not payload or any(not payload[key].strip() for key in ("name", "originalName", "type") if key in payload):
        raise ZiplineError("arguments", "Provide at least one valid metadata field to update.")
    for tag in payload.get("tags", []):
        _segment(tag)
    path = FILES + "/" + _segment(file_id)
    _file(settings, file_id)
    result = _receipt(_json_request(settings, "PATCH", path, payload), file_id)
    result.pop("password", None)
    return {"file": result}


def _folders_list(settings, args):
    query = {"noincl": str(not args.get("include_files", False)).lower()}
    if "root" in args:
        query["root"] = str(args["root"]).lower()
    if "parent_id" in args:
        _segment(args["parent_id"])
        query["parentId"] = args["parent_id"]
    rows = _request(settings, "GET", FOLDERS + "?" + urlencode(query))
    if not isinstance(rows, list):
        raise ZiplineError("response", "Zipline did not return a folder list.")
    return {"folders": [_receipt(row) for row in rows]}


def _folder_fields(args):
    payload = {}
    for field, remote in (("name", "name"), ("is_public", "isPublic"),
                          ("allow_uploads", "allowUploads"), ("parent_id", "parentId")):
        if field in args:
            payload[remote] = args[field]
    if "name" in payload and not payload["name"].strip():
        raise ZiplineError("arguments", "Folder name must not be blank.")
    if payload.get("parentId") is not None:
        _segment(payload["parentId"])
    return payload


def _folder_create(settings, args):
    payload = {"isPublic": False, **_folder_fields(args)}
    return {"folder": _receipt(_json_request(settings, "POST", FOLDERS, payload))}


def _folder_update(settings, args):
    payload = _folder_fields(args)
    folder_id = args["folder_id"]
    if not payload or payload.get("parentId") == folder_id:
        raise ZiplineError("arguments", "Provide a folder change and do not make a folder its own parent.")
    path = FOLDERS + "/" + _segment(folder_id)
    return {"folder": _receipt(_json_request(settings, "PATCH", path, payload), folder_id)}


def _folder_delete(settings, args):
    folder_id = args["folder_id"]
    delete_files = args.get("delete_files", False)
    result = _json_request(settings, "DELETE", FOLDERS + "/" + _segment(folder_id), {
        "delete": "folder", "childrenAction": "cascade-files" if delete_files else "root",
    })
    if not isinstance(result, dict) or result.get("success") is not True:
        raise ZiplineError("response", "Zipline did not confirm folder deletion. Check the listing.")
    return {"folder_id": folder_id, "deleted": True, "delete_files": delete_files}


def _folder_members(settings, args, *, add):
    folder_id = args["folder_id"]
    path = FOLDERS + "/" + _segment(folder_id)
    for file_id in args["file_ids"]:
        _segment(file_id)
    succeeded, failed = [], []
    for file_id in args["file_ids"]:
        try:
            if add:
                result = _json_request(settings, "PUT", path, {"id": file_id})
            else:
                result = _json_request(settings, "DELETE", path, {"delete": "file", "id": file_id})
                result = result.get("folder") if isinstance(result, dict) else None
            _receipt(result, folder_id)
        except ZiplineError as err:
            failed.append({"id": file_id, "error": err.detail})
        else:
            succeeded.append(file_id)
    return {"ok": not failed, "folder_id": folder_id, "succeeded": succeeded, "failed": failed}


def _folder_add_files(settings, args):
    return _folder_members(settings, args, add=True)


def _folder_remove_files(settings, args):
    return _folder_members(settings, args, add=False)


def _raw_blocks(response):
    if response.status != 200:
        raise ZiplineError("response", "Zipline did not return a complete raw file response.")
    while block := response.read(CHUNK_SIZE):
        yield block
    if response.length not in (None, 0):
        raise ZiplineError("response", "Zipline ended the raw file response early.")


def _raw_path(settings, file_id, *, password=None, download=False):
    path = FILES + "/" + _segment(file_id)
    query = {"download": "true"} if download else {}
    if password is not None:
        result = _json_request(settings, "POST", path + "/password", {"password": password})
        token = result.get("token") if isinstance(result, dict) and result.get("success") is True else None
        if not isinstance(token, str) or not token:
            raise ZiplineError("response", "Zipline did not grant access to the protected file.")
        query["token"] = token
    return path + "/raw" + ("?" + urlencode(query) if query else "")


def _check_destination(path, settings, overwrite):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not overwrite:
        raise ZiplineError("exists", "The destination already exists. Set overwrite to replace it.")
    if (not stat.S_ISREG(info.st_mode) or settings.token_inode == (info.st_dev, info.st_ino)):
        raise ZiplineError("file", "The destination is not a replaceable regular file.")


def _download(settings, args):
    path = Path(os.path.abspath(Path(args["dest_path"]).expanduser()))
    overwrite = args.get("overwrite", False)
    staging = None
    try:
        _check_destination(path, settings, overwrite)
        file_id = args["id"]
        _file(settings, file_id)
        raw_path = _raw_path(settings, file_id, password=args.get("password"), download=True)
        digest, size = hashlib.sha256(), 0
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".zipline-", delete=False) as file:
            staging = Path(file.name)
            with _response(settings, "GET", raw_path, headers={"Accept": "*/*"}) as response:
                mime = (response.getheader("Content-Type") or "application/octet-stream").split(";", 1)[0].strip()
                for block in _raw_blocks(response):
                    try:
                        file.write(block)
                    except OSError:
                        raise ZiplineError("file", "Could not write the local download.") from None
                    digest.update(block)
                    size += len(block)
        if overwrite:
            _check_destination(path, settings, overwrite=True)
            os.replace(staging, path)
        else:
            os.link(staging, path)  # Atomic no-clobber, even if a file appeared during transfer.
    except FileExistsError:
        raise ZiplineError("exists", "The destination already exists. Set overwrite to replace it.") from None
    except (OSError, ValueError, RuntimeError):
        raise ZiplineError("file", "Could not write the local download. Check the destination directory.") from None
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)
    return {"path": str(path), "size_bytes": size, "sha256": digest.hexdigest(), "mime": mime}


def _pillow():
    try:
        from PIL import Image, ImageDraw, ImageFont, ImageOps
    except ImportError:
        raise ZiplineError("dependency", "Pillow is required for Zipline image previews.") from None
    return Image, ImageDraw, ImageFont, ImageOps


def _preview(settings, row, bounds, *, password=None):
    Image, _, _, ImageOps = _pillow()
    mime = row.get("type")
    if not isinstance(mime, str) or not mime.lower().startswith("image/"):
        raise ZiplineError("image", "The file is not an image.")
    path = _raw_path(settings, row["id"], password=password)
    with io.BytesIO() as raw:
        with _response(settings, "GET", path, headers={"Accept": "image/*"}) as response:
            if response.length is not None and response.length > MAX_IMAGE_BYTES:
                raise ZiplineError("image_limit", "The image exceeds the preview byte limit.")
            for block in _raw_blocks(response):
                if raw.tell() + len(block) > MAX_IMAGE_BYTES:
                    raise ZiplineError("image_limit", "The image exceeds the preview byte limit.")
                raw.write(block)
        raw.seek(0)
        try:
            with Image.open(raw) as image:
                if image.width * image.height > MAX_IMAGE_PIXELS:
                    raise ZiplineError("image_limit", "The image exceeds the preview pixel limit.")
                with ImageOps.exif_transpose(image) as oriented:
                    oriented.thumbnail(bounds, Image.Resampling.LANCZOS)
                    if "A" in oriented.getbands() or "transparency" in oriented.info:
                        with oriented.convert("RGBA") as rgba:
                            background = Image.new("RGB", rgba.size, "white")
                            background.paste(rgba, mask=rgba.getchannel("A"))
                            return background
                    return oriented.convert("RGB")
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise ZiplineError("image_limit", "The image exceeds the preview pixel limit.") from None
        except (OSError, ValueError, SyntaxError):
            raise ZiplineError("image", "Pillow could not decode the image.") from None


def _inline(image, details):
    with io.BytesIO() as output:
        image.save(output, "JPEG", quality=88, optimize=True, exif=b"")
        data = base64.b64encode(output.getvalue()).decode("ascii")
    text = json.dumps({"ok": True, **details}, ensure_ascii=False, separators=(",", ":"))
    return {"_multimodal": True, "content": [
        {"type": "text", "text": text},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + data}},
    ], "text_summary": text + "\nJPEG preview available on vision-capable Hermes routes."}


def _view_image(settings, args):
    row = _file(settings, args["id"])
    edge = args.get("max_px", 1280)
    with _preview(settings, row, (edge, edge), password=args.get("password")) as image:
        return _inline(image, {"id": row["id"], "name": row.get("originalName") or row.get("name"),
                               "width": image.width, "height": image.height, "mime": "image/jpeg"})


def _sheet_rows(settings, args):
    if "ids" not in args:
        return _list(settings, {"perpage": MAX_SHEET, **args})["page"][:MAX_SHEET]
    if len(args) != 1:
        raise ZiplineError("arguments", "Use ids by themselves, or use folder and page/search options.")
    for file_id in args["ids"]:
        _segment(file_id)
    rows = []
    for file_id in args["ids"]:
        page = _list(settings, {"perpage": 100, "searchField": "id", "searchQuery": file_id})["page"]
        rows.append(next((row for row in page if row.get("id") == file_id), {"id": file_id, "missing": True}))
    return rows


def _view_sheet(settings, args):
    Image, ImageDraw, ImageFont, _ = _pillow()
    rows = _sheet_rows(settings, args)
    if not rows:
        return {"legend": [], "message": "No files match this selection."}
    columns, width, height = min(5, len(rows)), 224, 172
    try:
        font = ImageFont.load_default(size=16)
        bitmap_font = False
    except TypeError:  # Pillow 10.0 has only its bitmap default font.
        font = ImageFont.load_default()
        bitmap_font = True
    with Image.new("RGB", (columns * width, ((len(rows) + columns - 1) // columns) * height), "#16202a") as sheet:
        draw = ImageDraw.Draw(sheet)
        legend = []
        for index, row in enumerate(rows, 1):
            file_id = _receipt(row)["id"]
            name = row.get("originalName") or row.get("name") or file_id
            x, y = ((index - 1) % columns) * width, ((index - 1) // columns) * height
            draw.rectangle((x + 4, y + 4, x + width - 5, y + height - 5), fill="#263441")
            entry = {"index": index, "id": file_id, "name": name, "url": row.get("url"), "type": row.get("type")}
            try:
                if row.get("missing"):
                    raise ZiplineError("not_found", "File ID not found in this account.")
                with _preview(settings, row, (width - 16, height - 38)) as tile:
                    sheet.paste(tile, (x + (width - tile.width) // 2, y + 8 + (height - 38 - tile.height) // 2))
            except ZiplineError as err:
                entry["preview_error"] = err.detail
                draw.text((x + 12, y + 59), "Preview unavailable", font=font, fill="#aab7c4")
            label = f"#{index}  " + "".join(c if c.isprintable() else " " for c in name)[:80]
            if bitmap_font:
                label = label.encode("latin-1", errors="replace").decode("latin-1")
            end = "..." if bitmap_font else "…"
            if draw.textlength(label, font=font) > width - 24:
                while draw.textlength(label + end, font=font) > width - 24:
                    label = label[:-1]
                label = label.rstrip() + end
            draw.text((x + 12, y + height - 25), label, font=font, fill="white")
            legend.append(entry)
        return _inline(sheet, {"legend": legend})


def _string(description, **extra):
    return {"type": "string", "description": description, **extra}


def _integer(description, minimum, maximum, **extra):
    return {"type": "integer", "description": description, "minimum": minimum, "maximum": maximum, **extra}


def _boolean(description):
    return {"type": "boolean", "description": description}


def _array(description, minimum=1, maximum=50):
    return {"type": "array", "description": description, "items": _string("Exact Zipline ID.", minLength=1),
            "minItems": minimum, "maxItems": maximum, "uniqueItems": True}


def _nullable(spec):
    return {**spec, "type": [spec["type"], "null"]}


FILE_ID = _string("Exact file ID from Zipline, not a filename or URL.", minLength=1)
FOLDER_ID = _string("Exact Zipline folder ID.", minLength=1)
FOLDER_NAME = _string("Folder name.", minLength=1)
IS_PUBLIC = _boolean("Whether the folder is public.")
SHARE_PASSWORD = _string("Share password for a protected file, not the API token.", minLength=1)
LIST_FILTERS = {
    "folder_id": FOLDER_ID,
    "page": _integer("Page number, starting at 1.", 1, MAX_INT, default=1),
    "searchField": _string("Field to search (server defaults to name).", enum=SEARCH_FIELDS),
    "searchQuery": _string("Search text, or comma-separated IDs for tags."),
    "favorite": _boolean("Set true to show favorites only."),
}
FOLDER_MEMBERS = {"folder_id": FOLDER_ID, "file_ids": _array("File IDs to process in order.")}


TOOLS = {
    "zipline_upload": (_upload, "Share one local file on Zipline; the URL may be public. Returns IDs and URLs.", {
        "path": _string("Local path to the exact file authorized for sharing.", minLength=1),
        "domain": _string("Override the configured public file domain for this upload."),
        "deletes_at": _string("Expiry such as 7d, date=<ISO date>, or never."),
        "max_views": _integer("Maximum views; 0 means no limit.", 0, MAX_INT),
        "password": _string("Optional share password, not the Zipline API token."),
        "folder": _string("Destination Zipline folder ID."),
        "original_name": _boolean("Save the original filename in metadata."),
        "format": _string("Zipline naming format.", enum=FORMATS),
    }, ["path"]),
    "zipline_list": (_list, "List one page of this account's Zipline files.", {
        **LIST_FILTERS, "perpage": _integer("Number of files per page.", 1, 100, default=25),
    }, []),
    "zipline_delete": (_delete, "Permanently delete the exact Zipline file authorized by the user.", {
        "id": FILE_ID,
    }, ["id"]),
    "zipline_view_image": (_view_image, "View one Zipline image as a native inline JPEG preview.", {
        "id": FILE_ID, "max_px": _integer("Maximum length of the longest edge in pixels.", 1, 2048, default=1280),
        "password": SHARE_PASSWORD,
    }, ["id"]),
    "zipline_view_sheet": (_view_sheet, "View a numbered sheet of up to 50 Zipline files with an ID and URL legend.", {
        "ids": _array("Exact IDs in display order. Do not combine with other options."),
        **LIST_FILTERS, "perpage": _integer("Number of slots on the sheet.", 1, MAX_SHEET, default=MAX_SHEET),
    }, []),
    "zipline_download_item": (_download, "Stream one Zipline file to an exact local destination and return its SHA-256.", {
        "id": FILE_ID, "dest_path": _string("Local filename in an existing directory.", minLength=1),
        "overwrite": _boolean("Replace an existing regular file only when true (default false)."),
        "password": SHARE_PASSWORD,
    }, ["id", "dest_path"]),
    "zipline_folders_list": (_folders_list, "List this account's folders; omit file contents by default.", {
        "include_files": _boolean("Include file metadata in each folder (default false)."),
        "root": _boolean("Use true to list only top-level folders."), "parent_id": FOLDER_ID,
    }, []),
    "zipline_folder_create": (_folder_create, "Create a folder on Zipline; private by default.", {
        "name": FOLDER_NAME, "is_public": IS_PUBLIC, "parent_id": FOLDER_ID,
    }, ["name"]),
    "zipline_folder_update": (_folder_update, "Update only the supplied fields on a Zipline folder.", {
        "folder_id": FOLDER_ID, "name": FOLDER_NAME, "is_public": IS_PUBLIC,
        "allow_uploads": _boolean("Whether the folder allows uploads from others."),
        "parent_id": _nullable(_string("Parent folder ID, or null to move to root.", minLength=1)),
    }, ["folder_id"]),
    "zipline_folder_delete": (_folder_delete, "Delete an authorized folder, preserving files and child folders at root by default.", {
        "folder_id": FOLDER_ID,
        "delete_files": _boolean("DANGER: also permanently delete all descendant folders and their files."),
    }, ["folder_id"]),
    "zipline_folder_add_files": (_folder_add_files, "Move files into a Zipline folder, including from other folders. Reports per-ID results.",
                                 FOLDER_MEMBERS, ["folder_id", "file_ids"]),
    "zipline_folder_remove_files": (_folder_remove_files, "Move files out of a Zipline folder to root without deleting them. Reports per-ID results.",
                                    FOLDER_MEMBERS, ["folder_id", "file_ids"]),
    "zipline_file_update": (_file_update, "Update only the supplied metadata fields on one exact Zipline file ID.", {
        "id": FILE_ID, "favorite": _boolean("Whether the file is a favorite."),
        "originalName": _string("Display filename.", minLength=1),
        "name": _string("Stored filename; renaming may change the URL.", minLength=1),
        "type": _string("MIME type; does not convert the file contents.", minLength=1),
        "maxViews": _integer("Maximum views; 0 removes the limit.", 0, MAX_INT),
        "password": _nullable(_string("Set a share password; null or an empty string clears it.")),
        "tags": _array("Replace all tags with these existing tag IDs; [] clears all tags.", minimum=0, maximum=100),
        "anonymous": _boolean("Whether Zipline hides the uploader's identity."),
    }, ["id"]),
}


def _valid(value, spec):
    kind = spec["type"]
    if isinstance(kind, list):
        if value is None:
            return "null" in kind
        kind = kind[0]
    if kind == "boolean":
        return type(value) is bool
    if kind == "integer":
        return type(value) is int and spec["minimum"] <= value <= spec["maximum"]
    if kind == "array":
        return (isinstance(value, list) and spec["minItems"] <= len(value) <= spec["maxItems"]
                and all(_valid(item, spec["items"]) for item in value) and len(set(value)) == len(value))
    return (isinstance(value, str) and len(value) >= spec.get("minLength", 0)
            and ("enum" not in spec or value in spec["enum"]))


def _valid_args(args, properties, required):
    return (isinstance(args, dict) and not (set(required) - args.keys() or args.keys() - properties.keys())
            and all(_valid(value, properties[name]) for name, value in args.items()))


def _handler(name):
    operation, _, properties, required = TOOLS[name]

    def handle(args, **_metadata):
        try:
            if not _valid_args(args, properties, required):
                raise ZiplineError("arguments", "Arguments do not match the Zipline tool schema.")
            result = operation(_profile_settings(), args)
            if result.get("_multimodal") is True:
                return result
            return json.dumps({"ok": True, **result}, allow_nan=False)
        except ZiplineError as err:
            return json.dumps({"ok": False, "error": err.detail})
        except (OSError, ValueError, TypeError, RecursionError):
            return json.dumps({"ok": False, "error": {
                "code": "zipline", "message": "Could not process the Zipline request or response."
            }})

    return handle


def _available():
    try:
        _profile_settings()
    except (ZiplineError, OSError, ValueError, TypeError):
        return False
    return True


def register(ctx):
    ctx.register_skill("zipline", Path(__file__).parent / "skills/zipline/SKILL.md",
                       description=SKILL_DESCRIPTION)
    for name, (_, description, properties, required) in TOOLS.items():
        ctx.register_tool(name=name, toolset="zipline", handler=_handler(name), check_fn=_available,
                          description=description, schema={"name": name, "description": description,
                              "parameters": {"type": "object", "properties": properties,
                                             "required": required, "additionalProperties": False}})
