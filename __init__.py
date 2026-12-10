"""Zipline v4.8+ tools for Hermes. No networking or credential reads at registration."""

import http.client
import json
import mimetypes
import os
import re
import stat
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
SKILL_DESCRIPTION = "Use to share, list or remove files hosted on Zipline."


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


def _request(settings, method, path, *, headers=None, body=None):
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
                if status == 204:
                    return NO_CONTENT
                raw = response.read(MAX_RESPONSE + 1)
                if len(raw) > MAX_RESPONSE or response.length not in (None, 0):
                    raise ZiplineError("response", "Zipline returned an oversized or incomplete response.")
        finally:
            conn.close()
    except (OSError, ValueError, http.client.HTTPException):
        raise ZiplineError("transport", "Zipline request failed. Check the listing before retrying a write.") from None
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
    result = _request(settings, "GET", "/api/user/files?" + urlencode(query))
    rows = result.get("page") if isinstance(result, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ZiplineError("response", "Zipline did not return a file page.")
    if settings.public_domain:
        for row in rows:
            url = row.get("url")
            if isinstance(url, str) and url.startswith("/") and not url.startswith("//"):
                row["url"] = settings.public_domain + url
    return result


def _delete(settings, args):
    file_id = args["id"]
    if file_id in (".", "..") or "/" in file_id or "\\" in file_id:
        raise ZiplineError("arguments", "Use one exact Zipline file ID, not a path or URL.")
    result = _request(settings, "DELETE", "/api/user/files/" + quote(file_id, safe=""))
    if result is not NO_CONTENT and (not isinstance(result, dict) or result.get("id") != file_id):
        raise ZiplineError("response", "Zipline did not confirm the requested file ID. Check the listing.")
    return {"deleted": True, "id": file_id}


def _string(description, **extra):
    return {"type": "string", "description": description, **extra}


def _integer(description, minimum, maximum, **extra):
    return {"type": "integer", "description": description, "minimum": minimum, "maximum": maximum, **extra}


def _boolean(description):
    return {"type": "boolean", "description": description}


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
        "page": _integer("Page number, starting at 1.", 1, MAX_INT, default=1),
        "perpage": _integer("Number of files per page.", 1, 100, default=25),
        "searchField": _string("Field to search (server defaults to name).", enum=SEARCH_FIELDS),
        "searchQuery": _string("Search text, or comma-separated IDs for tags."),
        "favorite": _boolean("Set true to show favorites only."),
    }, []),
    "zipline_delete": (_delete, "Permanently delete the exact Zipline file authorized by the user.", {
        "id": _string("Exact file ID from zipline_upload or zipline_list.", minLength=1),
    }, ["id"]),
}


def _valid_args(args, properties, required):
    if not isinstance(args, dict) or set(required) - args.keys() or args.keys() - properties.keys():
        return False
    for name, value in args.items():
        spec = properties[name]
        if spec["type"] == "boolean":
            valid = type(value) is bool
        elif spec["type"] == "integer":
            valid = type(value) is int and spec["minimum"] <= value <= spec["maximum"]
        else:
            valid = (isinstance(value, str) and len(value) >= spec.get("minLength", 0)
                     and ("enum" not in spec or value in spec["enum"]))
        if not valid:
            return False
    return True


def _handler(name):
    operation, _, properties, required = TOOLS[name]

    def handle(args, **_metadata):
        try:
            if not _valid_args(args, properties, required):
                raise ZiplineError("arguments", "Arguments do not match the Zipline tool schema.")
            return json.dumps({"ok": True, **operation(_profile_settings(), args)}, allow_nan=False)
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
