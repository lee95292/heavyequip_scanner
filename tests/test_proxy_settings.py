import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from crawl.proxy_settings import international_proxy, required_proxy


class ProxySettingsTests(unittest.TestCase):
    def test_private_file_and_process_override(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"HOME": temp}, clear=True):
            path = Path(temp) / ".config/heavyequip-international/proxy.env"
            path.parent.mkdir(parents=True)
            path.write_text("INTERNATIONAL_HTTP_PROXY=http://file.invalid:80\n")
            self.assertEqual(international_proxy(), "http://file.invalid:80")
            os.environ["INTERNATIONAL_HTTP_PROXY"] = "http://process.invalid:81"
            self.assertEqual(international_proxy(), "http://process.invalid:81")

    def test_missing_or_malformed_settings_stop_before_connecting(self):
        for value in ("", "direct", "http://test.invalid:bad", "http://test.invalid/extra"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "GREEN_PROXY_URL"):
                required_proxy({"GREEN_PROXY_URL": value, "HTTP_PROXY": "http://other.invalid"}, "GREEN_PROXY_URL")
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"HOME": temp, "HTTPS_PROXY": "http://other.invalid"}, clear=True):
            with self.assertRaisesRegex(ValueError, "INTERNATIONAL_HTTP_PROXY"):
                international_proxy()
