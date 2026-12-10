import base64
import hashlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, call, patch
from urllib.parse import parse_qs, urlsplit

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("hermes_zipline_test_plugin", ROOT / "__init__.py")
zipline = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = zipline
SPEC.loader.exec_module(zipline)

TOKEN = "fixture-account-token"


class FakeResponse(io.BytesIO):
    def __init__(self, value=None, *, status=200, raw=None, length=None, mime=None):
        super().__init__(json.dumps(value).encode() if raw is None else raw)
        self.status = status
        self.length = length
        self.mime = mime

    def getheader(self, name):
        return self.mime if name.lower() == "content-type" else None

    def read(self, size=-1):
        block = super().read(size)
        if self.length is not None:
            self.length -= len(block)
        return block


def fixture_image(*, oriented=False):
    with Image.new("RGB", (200, 80), "red") as image, io.BytesIO() as data:
        ImageDraw.Draw(image).rectangle((100, 0, 199, 79), fill="blue")
        exif = image.getexif()
        if oriented:
            exif[274] = 6
        image.save(data, "PNG", exif=exif)
        return data.getvalue()


class ZiplineTests(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = {"endpoint": "https://zipline.example.test"}
        self.env = {"ZIPLINE_TOKEN": TOKEN}
        self.settings = self.enterContext(patch.object(zipline, "_profile_settings", side_effect=self.resolve))
        self.https = self.enterContext(patch.object(zipline.http.client, "HTTPSConnection"))
        self.connection = self.https.return_value
        self.ctx = Mock()
        zipline.register(self.ctx)
        self.tools = {c.kwargs["name"]: c.kwargs for c in self.ctx.register_tool.call_args_list}

    def resolve(self):
        return zipline._resolve(self.config, self.home, self.env)

    def call(self, operation, **kwargs):
        result = self.tools[f"zipline_{operation}"]["handler"](kwargs)
        return json.loads(result) if isinstance(result, str) else result

    def image_result(self, result):
        self.assertIs(result["_multimodal"], True)
        text, image = result["content"]
        self.assertEqual((text["type"], image["type"]), ("text", "image_url"))
        self.assertIn(text["text"], result["text_summary"])
        header, data = image["image_url"]["url"].split(",", 1)
        self.assertEqual(header, "data:image/jpeg;base64")
        decoded = Image.open(io.BytesIO(base64.b64decode(data, validate=True)))
        self.addCleanup(decoded.close)
        self.assertEqual(decoded.format, "JPEG")
        return json.loads(text["text"]), decoded

    def wire(self):
        return [(method, path, json.loads(c.kwargs["body"]) if c.kwargs["body"] else None)
                for c in self.connection.request.call_args_list for method, path in [c.args]]

    def test_registration_is_offline_and_skill_is_bundled(self):
        self.settings.assert_not_called()
        self.https.assert_not_called()
        self.assertEqual(set(self.tools), {"zipline_upload", "zipline_list", "zipline_delete", "zipline_view_image",
            "zipline_view_sheet", "zipline_download_item", "zipline_folders_list", "zipline_folder_create",
            "zipline_folder_update", "zipline_folder_delete", "zipline_folder_add_files",
            "zipline_folder_remove_files", "zipline_file_update"})
        name, skill_path = self.ctx.register_skill.call_args.args
        self.assertEqual(name, "zipline")
        self.assertIn("zipline_delete", skill_path.read_text())

    def test_endpoint_required_and_proxy_independent_api_origin(self):
        self.connection.getresponse.return_value = FakeResponse({"page": [], "pages": 0, "total": 0})
        self.assertEqual(self.call("list"), {"ok": True, "page": [], "pages": 0, "total": 0})
        self.https.assert_called_once_with("zipline.example.test", None, timeout=60)
        self.connection.request.assert_called_once_with("GET", "/api/user/files?page=1&perpage=25",
            body=None, headers={"Authorization": TOKEN, "Accept": "application/json"})
        self.connection.close.assert_called_once()
        self.config.pop("endpoint")
        self.assertEqual(self.call("list")["error"]["code"], "config")

    def test_config_uses_hermes_top_level_and_profile_home(self):
        token_path = self.home / "secrets" / "account.token"
        token_path.parent.mkdir()
        token_path.write_text("file-wins\n")
        cfg = ModuleType("hermes_cli.config")
        cfg.load_config_readonly = lambda: {"zipline": {
            "token_file": "secrets/account.token", "endpoint": "https://api.example.test:8443/",
            "public_domain": "files.example.test", "token_env": "CUSTOM_TOKEN",
        }}
        constants = ModuleType("hermes_constants")
        constants.get_hermes_home = lambda: self.home
        with patch.dict(sys.modules, {"hermes_cli": ModuleType("hermes_cli"),
                                     "hermes_cli.config": cfg, "hermes_constants": constants}), \
             patch.dict(zipline.os.environ, {"CUSTOM_TOKEN": "env-loses"}, clear=True):
            # Invoke the unpatched adapter so the test exercises the real host boundary.
            value = PROFILE_SETTINGS()
        self.assertEqual(value.endpoint, "https://api.example.test:8443")
        self.assertEqual(value.public_domain, "https://files.example.test")
        self.assertEqual(value.token, "file-wins")
        self.assertNotIn("file-wins", repr(value))

    def test_custom_environment_and_tool_availability(self):
        self.config["token_env"] = "CUSTOM_TOKEN"
        eligible = self.tools["zipline_list"]["check_fn"]
        self.assertFalse(eligible())
        self.env["CUSTOM_TOKEN"] = "  custom-value\n"
        self.assertTrue(eligible())
        self.assertEqual(self.resolve().token, "custom-value")
        self.https.assert_not_called()

    def test_missing_or_invalid_file_fails_closed_without_raw_path(self):
        path = self.home / "private-path-marker.token"
        self.config["token_file"] = str(path)
        for contents in (None, b" ", b"injected\nheader", b"\x00\xff"):
            with self.subTest(contents=contents):
                if contents is not None:
                    path.write_bytes(contents)
                result = self.call("list")
                self.assertEqual(result["error"]["code"], "credentials")
                self.assertNotIn(str(path), str(result))
                self.assertNotIn(TOKEN, str(result))
        self.https.assert_not_called()

    def test_invalid_endpoint_is_rejected_without_leaking_value(self):
        for invalid in ("http://example.test", f"https://{TOKEN}@example.test", "https://x:70000",
                        "https://x/?", "https://x/#", "https://x\n"):
            with self.subTest(invalid=invalid):
                self.config["endpoint"] = invalid
                result = self.call("list")
                self.assertEqual(result["error"]["code"], "config")
                self.assertNotIn(invalid, str(result))
        self.https.assert_not_called()

    def test_streamed_multipart_and_upload_headers(self):
        self.config.update(endpoint="https://api.example.test:8443", public_domain="https://files.example.test")
        path = self.home / 'quarter "one".pdf'
        payload = b"\x00\x80\xff\r\n" * 32_000
        path.write_bytes(payload)
        receipt = {"files": [{"id": "f-1", "type": "application/pdf", "url": "https://files.example.test/a.pdf"}]}
        self.connection.getresponse.return_value = FakeResponse(receipt)

        def consume(method, route, *, body, headers):
            self.assertEqual((method, route), ("POST", "/api/upload"))
            self.assertEqual(headers, {
                "Authorization": TOKEN, "Accept": "application/json",
                "x-zipline-domain": "files.example.test", "x-zipline-deletes-at": "7d",
                "x-zipline-max-views": "5", "x-zipline-password": "fixture-share-pass",
                "x-zipline-folder": "folder-1", "x-zipline-original-name": "true", "x-zipline-format": "uuid",
                "Content-Length": headers["Content-Length"], "Content-Type": headers["Content-Type"],
            })
            frames = list(body)
            self.assertGreater(len(frames), 3)
            self.assertLessEqual(max(map(len, frames)), zipline.CHUNK_SIZE)
            wire = b"".join(frames)
            self.assertEqual(int(headers["Content-Length"]), len(wire))
            msg = BytesParser(policy=policy.default).parsebytes(
                f'Content-Type: {headers["Content-Type"]}\r\n\r\n'.encode() + wire)
            (part,) = msg.iter_parts()
            self.assertEqual(part.get_param("name", header="Content-Disposition"), "file")
            self.assertEqual(part.get_filename(), path.name)
            self.assertEqual(part.get_content_type(), "application/pdf")
            self.assertEqual(part.get_payload(decode=True), payload)
            self.assertTrue(wire.endswith(f"\r\n--{msg.get_boundary()}--\r\n".encode()))

        self.connection.request.side_effect = consume
        result = self.call("upload", path=str(path), deletes_at="7d", max_views=5, password="fixture-share-pass",
                           folder="folder-1", original_name=True, format="uuid")
        self.assertEqual(result, {"ok": True, **receipt})
        self.https.assert_called_once_with("api.example.test", 8443, timeout=60)

    def test_explicit_domain_override_and_minimal_upload(self):
        self.config["public_domain"] = "files.example.test"
        file = self.home / "document.txt"
        file.touch()
        self.connection.getresponse.side_effect = [FakeResponse({"files": [
            {"id": "a", "type": "text/plain", "url": "https://other.example.test/a"}]}) for _ in range(2)]
        self.assertTrue(self.call("upload", path=str(file), domain="https://other.example.test")["ok"])
        self.assertEqual(self.connection.request.call_args.kwargs["headers"]["x-zipline-domain"], "other.example.test")
        self.config = {"endpoint": "https://zipline.example.test"}
        self.assertTrue(self.call("upload", path=str(file))["ok"])
        headers = self.connection.request.call_args.kwargs["headers"]
        self.assertFalse(any(k.startswith("x-zipline-") for k in headers))

    def test_list_filters_and_relative_urls(self):
        self.config["public_domain"] = "files.example.test"
        self.connection.getresponse.return_value = FakeResponse({"page": [
            {"id": "1", "url": "/u/report.pdf"}, {"id": "2", "url": "https://old.example.test/file"}],
            "total": 12, "pages": 4})
        result = self.call("list", page=2, perpage=3, searchField="originalName", searchQuery="a&б +", favorite=False)
        self.assertEqual(result["page"], [{"id": "1", "url": "https://files.example.test/u/report.pdf"},
                                          {"id": "2", "url": "https://old.example.test/file"}])
        self.assertEqual((result["total"], result["pages"]), (12, 4))
        verb, route = self.connection.request.call_args.args
        u = urlsplit(route)
        self.assertEqual((verb, u.path), ("GET", "/api/user/files"))
        self.assertEqual(parse_qs(u.query), {"page": ["2"], "perpage": ["3"], "searchField": ["originalName"],
                                            "searchQuery": ["a&б +"], "favorite": ["false"]})

    def test_delete_uses_single_encoded_segment(self):
        self.connection.getresponse.side_effect = [FakeResponse({"id": "file ?#%"}) for _ in range(2)]
        self.assertEqual(self.call("delete", id="file ?#%"), {"ok": True, "id": "file ?#%", "deleted": True})
        path = "/api/user/files/file%20%3F%23%25"
        headers = {"Authorization": TOKEN, "Accept": "application/json"}
        self.assertEqual(self.connection.request.call_args_list, [
            call("GET", path, body=None, headers=headers), call("DELETE", path, body=None, headers=headers)])

    def test_delete_distinguishes_no_content_from_bad_receipts(self):
        for response, ok in ((FakeResponse(status=204, raw=b""), True),
                             (FakeResponse(None), False), (FakeResponse({"id": "different"}), False)):
            self.connection.getresponse.side_effect = [FakeResponse({"id": "target"}), response]
            self.assertIs(self.call("delete", id="target")["ok"], ok)

    def test_file_name_alias_never_dispatches_a_write_or_raw_get(self):
        for operation, extra in (("delete", {}), ("file_update", {"favorite": True}),
                                 ("download_item", {"dest_path": str(self.home / "result")}), ("view_image", {})):
            self.connection.getresponse.return_value = FakeResponse({"id": "actual-id", "name": "alias.png"})
            self.connection.request.reset_mock()
            self.assertEqual(self.call(operation, id="alias.png", **extra)["error"]["code"], "response")
            self.assertEqual(self.wire(), [("GET", "/api/user/files/alias.png", None)])

    def test_invalid_arguments_do_not_dispatch(self):
        file = self.home / "file.txt"
        file.write_text("fixture")
        cases = [("list", {"perpage": 101}), ("list", {"page": True}), ("list", {"favorite": "true"}),
                 ("delete", {"id": "../other"}), ("delete", {}), ("upload", {"path": str(file), "format": "?"}),
                 ("upload", {"path": str(file), "password": "hidden\r\nInjected: yes"})]
        for verb, args in cases:
            with self.subTest(verb=verb, args=args):
                result = self.call(verb, **args)
                self.assertEqual(result["error"]["code"], "arguments")
                self.assertNotIn("hidden", str(result))
        self.https.assert_not_called()

    def test_credential_file_and_link_cannot_be_uploaded(self):
        token_file = self.home / "secrets.token"
        token_file.write_text(TOKEN)
        link = self.home / "share.txt"
        link.hardlink_to(token_file)
        self.config["token_file"] = str(token_file)
        for path in (token_file, link):
            result = self.call("upload", path=str(path))
            self.assertEqual(result["error"]["code"], "file")
            self.assertNotIn(str(path), str(result))
        self.https.assert_not_called()

    def test_http_errors_and_redirects_do_not_read_body_or_follow(self):
        for status in (302, 401, 403, 429, 500):
            with self.subTest(status=status):
                self.https.reset_mock()
                response = FakeResponse(status=status, raw=f"{TOKEN} {self.home}/private.token".encode())
                response.read = Mock(side_effect=AssertionError("Must not read error bodies"))
                self.connection.getresponse.return_value = response
                result = self.call("list")
                self.assertEqual(result["error"], {"code": "http", "message": f"Zipline returned HTTP {status}.",
                                                   "status": status})
                self.https.assert_called_once()
                response.read.assert_not_called()

    def test_transport_and_invalid_json_do_not_echo_diagnostics(self):
        marker = f"{TOKEN} {self.home}/private.token"
        self.connection.request.side_effect = OSError(marker)
        result = self.call("list")
        self.assertEqual(result["error"]["code"], "transport")
        self.assertNotIn(marker, str(result))
        self.connection.request.side_effect = None
        self.connection.getresponse.return_value = FakeResponse(raw=marker.encode())
        result = self.call("list")
        self.assertEqual(result["error"]["code"], "response")
        self.assertNotIn(TOKEN, str(result))
        self.assertNotIn(str(self.home), str(result))

    def test_folder_list_create_update_and_both_deletion_scopes(self):
        folder = {"id": "folder-1", "name": "Drafts", "public": False}
        self.connection.getresponse.side_effect = [FakeResponse([folder]), FakeResponse(folder),
            FakeResponse({**folder, "name": "Review"}), FakeResponse({"success": True}), FakeResponse({"success": True})]
        self.assertEqual(self.call("folders_list", include_files=True, parent_id="parent ?")["folders"], [folder])
        self.assertEqual(self.call("folder_create", name="Drafts")["folder"], folder)
        self.assertEqual(self.call("folder_update", folder_id="folder-1", name="Review", parent_id=None,
                                   allow_uploads=False, is_public=True)["folder"]["name"], "Review")
        self.assertFalse(self.call("folder_delete", folder_id="folder-1")["delete_files"])
        self.assertTrue(self.call("folder_delete", folder_id="folder-1", delete_files=True)["delete_files"])
        self.assertEqual(self.wire(), [
            ("GET", "/api/user/folders?noincl=false&parentId=parent+%3F", None),
            ("POST", "/api/user/folders", {"name": "Drafts", "isPublic": False}),
            ("PATCH", "/api/user/folders/folder-1",
             {"name": "Review", "parentId": None, "allowUploads": False, "isPublic": True}),
            ("DELETE", "/api/user/folders/folder-1", {"delete": "folder", "childrenAction": "root"}),
            ("DELETE", "/api/user/folders/folder-1", {"delete": "folder", "childrenAction": "cascade-files"}),
        ])

    def test_folder_moves_are_single_id_requests_with_partial_results(self):
        folder = {"id": "folder-1"}
        path = "/api/user/folders/folder-1"
        self.connection.getresponse.side_effect = [FakeResponse(folder), FakeResponse(status=404), FakeResponse(folder),
                                                   FakeResponse({"folder": folder}), FakeResponse({"folder": folder})]
        result = self.call("folder_add_files", folder_id="folder-1", file_ids=["a", "missing", "b"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["succeeded"], ["a", "b"])
        self.assertEqual([(part["id"], part["error"]["status"]) for part in result["failed"]], [("missing", 404)])
        self.assertEqual(self.call("folder_remove_files", folder_id="folder-1", file_ids=["a", "b"]),
                         {"ok": True, "folder_id": "folder-1", "succeeded": ["a", "b"], "failed": []})
        self.assertEqual(self.wire(), [("PUT", path, {"id": k}) for k in ("a", "missing", "b")] +
                         [("DELETE", path, {"delete": "file", "id": k}) for k in ("a", "b")])

    def test_file_patch_keeps_false_zero_null_and_empty_tags(self):
        row = {"id": "file-1", "originalName": "new.png", "password": "never-echo"}
        self.connection.getresponse.side_effect = [FakeResponse(row), FakeResponse(row)]
        changes = {"originalName": "new.png", "favorite": False, "maxViews": 0, "password": None, "tags": []}
        result = self.call("file_update", id="file-1", **changes)
        self.assertEqual(result, {"ok": True, "file": {"id": "file-1", "originalName": "new.png"}})
        self.assertEqual(self.wire(), [("GET", "/api/user/files/file-1", None),
                                      ("PATCH", "/api/user/files/file-1", changes)])

    def test_new_argument_errors_stop_before_any_http(self):
        cases = [("view_image", {"id": "x", "max_px": True}), ("view_sheet", {"ids": ["x"], "page": 1}),
                 ("view_sheet", {"ids": [str(i) for i in range(51)]}), ("view_sheet", {"perpage": 51}),
                 ("folder_add_files", {"folder_id": "f", "file_ids": ["a", "../b"]}),
                 ("folder_remove_files", {"folder_id": "f", "file_ids": ["a", "a"]}),
                 ("folder_update", {"folder_id": "f", "parent_id": "f"}), ("folder_create", {"name": "  "}),
                 ("file_update", {"id": "f"}), ("file_update", {"id": "f", "tags": [False]}),
                 ("folder_delete", {"folder_id": "f", "delete_files": "true"})]
        for tool, args in cases:
            with self.subTest(tool=tool, args=args):
                self.assertEqual(self.call(tool, **args)["error"]["code"], "arguments")
        self.https.assert_not_called()

    def test_view_image_corrects_exif_and_resizes_actual_pixels(self):
        self.connection.getresponse.side_effect = [FakeResponse({"id": "one", "type": "image/png"}),
                                                   FakeResponse(raw=fixture_image(oriented=True))]
        detail, image = self.image_result(self.call("view_image", id="one", max_px=100))
        self.assertEqual((detail["width"], detail["height"], image.size), (40, 100, (40, 100)))
        self.assertNotIn(274, image.getexif())
        self.assertGreater(image.getpixel((20, 10))[0], 240)
        self.assertGreater(image.getpixel((20, 90))[2], 240)
        self.assertEqual(self.wire(), [("GET", "/api/user/files/one", None), ("GET", "/api/user/files/one/raw", None)])

    def test_protected_view_uses_an_encoded_access_grant_without_returning_it(self):
        grant = "fixture-grant?&"
        self.connection.getresponse.side_effect = [FakeResponse({"id": "one", "type": "image/png"}),
            FakeResponse({"success": True, "token": grant}), FakeResponse(raw=fixture_image())]
        result = self.call("view_image", id="one", password="fixture-password")
        self.image_result(result)
        self.assertNotIn(grant, str(result))
        self.assertNotIn("fixture-password", str(result))
        self.assertEqual(self.wire()[1:], [("POST", "/api/user/files/one/password", {"password": "fixture-password"}),
                                         ("GET", "/api/user/files/one/raw?token=fixture-grant%3F%26", None)])
        self.assertTrue(all(c.kwargs["headers"]["Authorization"] == TOKEN for c in self.connection.request.call_args_list))

    def test_preview_caps_both_downloaded_and_decoded_image(self):
        raw = fixture_image()
        for cap, limit in (("MAX_IMAGE_BYTES", 10), ("MAX_IMAGE_PIXELS", 10)):
            with self.subTest(cap=cap), patch.object(zipline, cap, limit):
                self.connection.getresponse.side_effect = [FakeResponse({"id": "one", "type": "image/png"}),
                                                           FakeResponse(raw=raw)]
                self.assertEqual(self.call("view_image", id="one")["error"]["code"], "image_limit")

    def test_sheet_panel_order_placeholders_urls_and_rendered_labels(self):
        self.config["public_domain"] = "files.example.test"
        photo = {"id": "photo", "originalName": "Снимок", "url": "/u/photo.png", "type": "image/png"}
        doc = {"id": "doc", "name": "Doc", "url": "https://different.example.test/share", "type": "text/plain"}
        self.connection.getresponse.side_effect = [FakeResponse({"page": [doc]}),
            FakeResponse({"page": [{"id": "missing-prefix"}]}), FakeResponse({"page": [photo]}),
            FakeResponse(raw=fixture_image())]
        info, image = self.image_result(self.call("view_sheet", ids=["doc", "missing", "photo"]))
        self.assertEqual([(r["index"], r["id"]) for r in info["legend"]], [(1, "doc"), (2, "missing"), (3, "photo")])
        a, b, c = info["legend"]
        self.assertEqual([a["preview_error"]["code"], b["preview_error"]["code"]], ["image", "not_found"])
        self.assertEqual(c, {"index": 3, "id": "photo", "name": "Снимок",
                             "url": "https://files.example.test/u/photo.png", "type": "image/png"})
        self.assertEqual(image.size, (3 * 224, 172))
        self.assertTrue(any(min(pixel) > 180 for pixel in image.crop((12, 144, 45, 165)).getdata()))
        self.assertGreater(image.getpixel((490, 65))[0], 200)
        self.assertEqual(self.wire()[-1], ("GET", "/api/user/files/photo/raw", None))
        self.assertTrue(all(host.args[0] == "zipline.example.test" for host in self.https.call_args_list))

    def test_sheet_folder_and_search_query_use_the_paginated_file_route(self):
        self.connection.getresponse.return_value = FakeResponse({"page": []})
        self.assertEqual(self.call("view_sheet", folder_id="f", page=2, perpage=14, searchField="type",
                                   searchQuery="image/", favorite=True)["legend"], [])
        _, route, _ = self.wire()[0]
        self.assertEqual(urlsplit(route).path, "/api/user/files")
        self.assertEqual(parse_qs(urlsplit(route).query), {"folder": ["f"], "page": ["2"], "perpage": ["14"],
                        "searchField": ["type"], "searchQuery": ["image/"], "favorite": ["true"]})

    def test_download_streams_and_hashes_original_with_explicit_overwrite(self):
        path = self.home / "result"
        payload = b"not a preview\0" * 12_000
        response = FakeResponse(raw=payload, length=len(payload), mime="text/plain; charset=utf-8")
        response.read = Mock(wraps=response.read)
        self.connection.getresponse.side_effect = [FakeResponse({"id": "one"}), response]
        path.write_bytes(b"old")
        self.assertEqual(self.call("download_item", id="one", dest_path=str(path))["error"]["code"], "exists")
        self.https.assert_not_called()
        result = self.call("download_item", id="one", dest_path=str(path), overwrite=True)
        self.assertEqual(path.read_bytes(), payload)
        self.assertEqual(result, {"ok": True, "path": str(path), "size_bytes": len(payload),
                                  "sha256": hashlib.sha256(payload).hexdigest(), "mime": "text/plain"})
        self.assertGreater(response.read.call_count, 2)
        self.assertTrue(all(c.args == (zipline.CHUNK_SIZE,) for c in response.read.call_args_list))
        self.assertEqual(self.wire()[-1], ("GET", "/api/user/files/one/raw?download=true", None))

    def test_incomplete_download_never_replaces_existing_file_or_leaves_partial(self):
        path = self.home / "result"
        path.write_bytes(b"old")
        self.connection.getresponse.side_effect = [FakeResponse({"id": "one"}), FakeResponse(raw=b"short", length=100)]
        self.assertEqual(self.call("download_item", id="one", dest_path=str(path), overwrite=True)["error"]["code"],
                         "response")
        self.assertEqual(path.read_bytes(), b"old")
        self.assertEqual(list(self.home.iterdir()), [path])

    def test_download_no_overwrite_guards_against_a_concurrent_destination(self):
        path = self.home / "result"

        def respond():
            yield FakeResponse({"id": "one"})
            path.write_bytes(b"other writer")
            yield FakeResponse(raw=b"download")

        self.connection.getresponse.side_effect = respond()
        self.assertEqual(self.call("download_item", id="one", dest_path=str(path))["error"]["code"], "exists")
        self.assertEqual(path.read_bytes(), b"other writer")
        self.assertEqual(list(self.home.iterdir()), [path])


PROFILE_SETTINGS = zipline._profile_settings

if __name__ == "__main__":
    unittest.main()
