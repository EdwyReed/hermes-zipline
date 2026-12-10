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
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("hermes_zipline_test_plugin", ROOT / "__init__.py")
zipline = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = zipline
SPEC.loader.exec_module(zipline)

TOKEN = "fixture-account-token"


class FakeResponse(io.BytesIO):
    def __init__(self, value=None, *, status=200, raw=None):
        super().__init__(json.dumps(value).encode() if raw is None else raw)
        self.status = status
        self.length = None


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
        return json.loads(self.tools[f"zipline_{operation}"]["handler"](kwargs))

    def test_registration_is_offline_and_skill_is_bundled(self):
        self.settings.assert_not_called()
        self.https.assert_not_called()
        self.assertEqual(set(self.tools), {"zipline_upload", "zipline_list", "zipline_delete"})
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
        self.connection.getresponse.return_value = FakeResponse({"id": "file ?#%"})
        self.assertEqual(self.call("delete", id="file ?#%"), {"ok": True, "id": "file ?#%", "deleted": True})
        self.connection.request.assert_called_once_with("DELETE", "/api/user/files/file%20%3F%23%25",
            body=None, headers={"Authorization": TOKEN, "Accept": "application/json"})

    def test_delete_distinguishes_no_content_from_bad_receipts(self):
        self.connection.getresponse.side_effect = [FakeResponse(status=204, raw=b""),
                                                  FakeResponse(None), FakeResponse({"id": "different"})]
        self.assertTrue(self.call("delete", id="target")["deleted"])
        for _ in range(2):
            self.assertEqual(self.call("delete", id="target")["error"]["code"], "response")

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


PROFILE_SETTINGS = zipline._profile_settings

if __name__ == "__main__":
    unittest.main()
