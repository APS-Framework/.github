import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import settings


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.rules = {"URL": "https", "TOKEN": "vault:api", "FLAG": {"pro": "false"}}
        self.uri = "https://example.vault.azure.net/secrets/api"
        self.entries = {
            "URL": {"value": "https://example.com"},
            "FLAG": {"value": "false"},
            "TOKEN": {"value": json.dumps({"uri": self.uri}),
                      "content_type": "application/vnd.microsoft.appconfig.keyvaultref+json;charset=utf-8"},
        }
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        contract = Path(directory.name, "settings.json")
        contract.write_text(json.dumps(self.rules))
        self.env = {
            "APP_CONFIG_NAME": "config", "APP_CONFIG_LABEL": "WEBSITE",
            "KEY_VAULT_NAME": "example", "TARGET_ENV": "pro", "APP_SETTINGS_FILE": str(contract),
            "APP_NAME": "app", "RESOURCE_GROUP": "rg", "SLOT": "staging",
            "RUNTIME_STACK": "NODE|24-lts", "STARTUP_COMMAND": "node server.js",
        }

    def test_validation_precedes_all_writes(self):
        for field, value in [("FLAG", "true"), ("URL", "http://example.org"), ("URL", ""),
                             ("TOKEN", json.dumps({"uri": self.uri + "-other"})),
                             ("TOKEN", json.dumps({"uri": "https://other.example/secrets/api"}))]:
            with self.subTest(field=field, value=value), patch.dict(self.entries[field], value=value), \
                    patch.object(settings, "load_label", return_value=self.entries), \
                    patch.object(settings, "az") as cli, patch.object(settings, "get_json") as read:
                with self.assertRaises(settings.ConfigError):
                    settings.configure(self.env, False)
                cli.assert_not_called()
                read.assert_not_called()
        for bad in [{}, dict(self.entries, UNKNOWN={"value": "x"})]:
            with self.assertRaises(settings.ConfigError):
                settings.resolve(bad, self.rules, "example", "pro")

    def test_approved_settings_and_slot(self):
        files = []
        def check(*args):
            self.assertEqual(args[args.index("--slot") + 1], "staging")
            self.assertNotIn("sensitive", str(args))
            if "--settings" in args:
                path = Path(args[args.index("--settings") + 1][1:])
                files.append(path)
                self.assertEqual(json.loads(path.read_text()),
                                 {"URL": "https://example.com", "TOKEN": "sensitive", "FLAG": "false"})
        with patch.object(settings, "load_label", return_value=self.entries), \
                patch.object(settings, "get_json", return_value={"value": "sensitive"}), \
                patch.object(settings, "az", side_effect=check) as cli, \
                contextlib.redirect_stdout(io.StringIO()) as log:
            settings.configure(self.env, True)
            cli.assert_not_called()
            settings.configure(self.env, False)
        self.assertEqual(cli.call_count, 2)
        self.assertEqual(len(files), 1)
        self.assertFalse(files[0].exists())
        self.assertNotIn("sensitive", log.getvalue())

    def test_partial_inputs_and_no_configuration(self):
        with patch.object(settings, "az") as cli:
            with self.assertRaises(settings.ConfigError):
                settings.configure(dict(self.env, APP_CONFIG_LABEL=""), False)
            settings.configure({"APP_NAME": "a", "RESOURCE_GROUP": "g"}, False)
            cli.assert_not_called()

    def test_label_pagination(self):
        pages = [{"items": [{"key": "A", "label": "WEB"}], "@nextLink": "/kv?after=abc"},
                 {"items": [{"key": "B", "label": "WEB"}]}]
        with patch.object(settings, "get_json", side_effect=pages):
            self.assertEqual(set(settings.load_label("example", "WEB")), {"A", "B"})
        pages[0]["@nextLink"] = "https://other.example/kv?after=abc"
        with patch.object(settings, "get_json", side_effect=pages) as read:
            with self.assertRaises(settings.ConfigError):
                settings.load_label("example", "WEB")
            self.assertEqual(read.call_count, 1)


if __name__ == "__main__":
    unittest.main()
