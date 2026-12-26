"""No network or Tk display needed for the updater policy tests."""
import io
import json
import ssl
import unittest
import urllib.request
from unittest.mock import Mock, patch

import SubtitleTranscriber as desktop


class UpdateChecks(unittest.TestCase):
    def test_tls_failure_stops_after_one_verified_attempt(self):
        error = ssl.SSLCertVerificationError("certificate verify failed")
        request = urllib.request.Request("https://api.github.com/repos/kaoshou/Video-to-Subtitle/releases/latest")
        with patch.object(urllib.request.OpenerDirector, "open", side_effect=error) as send, \
                patch.object(ssl, "_create_unverified_context", side_effect=AssertionError("unverified")) as bypass:
            with self.assertRaises(ssl.SSLCertVerificationError):
                desktop.safe_urlopen(request)
            bypass.assert_not_called()
            self.assertEqual(send.call_count, 1)

    def test_update_uses_fixed_project_page(self):
        app = Mock()
        app.after.side_effect = lambda delay, callback: callback()
        data = dict(tag_name="v99.9.9", body="新增功能", html_url="https://example.invalid/")
        with patch.object(desktop, "safe_urlopen", return_value=io.BytesIO(json.dumps(data).encode())):
            desktop.App.check_for_updates(app)
        self.assertEqual(app.show_update_dialog.call_args.args[1],
                         "https://github.com/kaoshou/Video-to-Subtitle/releases/latest")

    def test_only_release_api_requests_use_verified_tls_and_no_redirects(self):
        with patch.object(urllib.request.OpenerDirector, "open", autospec=True) as send:
            for url in ("http://api.github.com/", "https://example.invalid/"):
                with self.assertRaises(ValueError):
                    desktop.safe_urlopen(urllib.request.Request(url))
            send.assert_not_called()
            desktop.safe_urlopen(urllib.request.Request(
                "https://api.github.com/repos/kaoshou/Video-to-Subtitle/commits/v2.12.2"))
            opener = send.call_args.args[0]
            https = next(h for h in opener.handlers if isinstance(h, urllib.request.HTTPSHandler))
            self.assertTrue(https._context.check_hostname)
            self.assertEqual(https._context.verify_mode, ssl.CERT_REQUIRED)
            redirect = next(h for h in opener.handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
            self.assertIsNone(redirect.redirect_request(None, None, 301, "", {}, "http://example.invalid/"))

    def test_invalid_release_metadata_does_not_prompt_or_fetch_commit(self):
        app = Mock()
        app.after.side_effect = lambda delay, callback: callback()
        with patch.object(desktop, "safe_urlopen", return_value=io.BytesIO(b'{"tag_name":"v99.0.0-beta"}')) as get:
            desktop.App.check_for_updates(app)
        get.assert_called_once()
        app.show_update_dialog.assert_not_called()
