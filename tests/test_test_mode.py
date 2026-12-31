import os
import sys
import unittest
from unittest.mock import Mock, patch

with patch.dict(sys.modules, {"logs": Mock()}), \
     patch.dict(os.environ, {"API_TOKEN": "test", "APPLICATION_ID": "123", "GOOGLE_API_TOKEN": "test"}, clear=True), \
     patch.object(sys, "argv", ["tests", "--env", "nonexistent-test-env"]):
    import config
    import http_client


class RegistrationTests(unittest.TestCase):
    def test_normal_mode_keeps_global_registration(self):
        with patch.object(http_client, "_post") as post:
            http_client.create_slash_command({"name": "skip"})
            post.assert_called_once_with("/applications/123/commands", body={"name": "skip"})


@unittest.skipUnless(hasattr(config.args, "test_mode"), "This version does not provide --test-mode")
class TestModeTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(config.args, "test_mode", True))
        self.enterContext(patch.dict(os.environ, {
            "API_TOKEN": "test", "APPLICATION_ID": "123", "TEST_GUILD_ID": "456"
        }, clear=True))

    def test_registration_is_scoped(self):
        settings = config.Config(env_file="nonexistent-test-env")
        with patch.object(http_client, "config", settings), patch.object(http_client, "_post") as post:
            http_client.create_slash_command({"name": "play"})
            post.assert_called_once_with("/applications/123/guilds/456/commands", body={"name": "play"})
        self.assertEqual(settings.google_api_token, "")

    def test_missing_guild_cannot_register_globally(self):
        for guild in ("", "invalid"):
            with patch.dict(os.environ, {"API_TOKEN": "test", "APPLICATION_ID": "123", "TEST_GUILD_ID": guild}):
                with self.assertRaises(config.MissingConfigError):
                    config.Config(env_file="nonexistent-test-env")
