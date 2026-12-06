import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import live_archive.instagram_accounts as instagram_accounts


class AccountConfigSafetyTests(unittest.TestCase):
    def test_private_api_requires_explicit_opt_in(self):
        account = instagram_accounts.InstagramAccount.from_dict({"label": "capture"})
        self.assertFalse(account.private_api_enabled)

        explicitly_enabled = instagram_accounts.InstagramAccount.from_dict(
            {"label": "capture", "private_api_enabled": True}
        )
        self.assertTrue(explicitly_enabled.private_api_enabled)

    def test_all_disabled_json_does_not_fall_back_to_legacy_env_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "instagram_accounts.json"
            path.write_text(
                json.dumps({"accounts": [{"label": "paused", "enabled": False}]}),
                encoding="utf-8",
            )
            with patch.object(instagram_accounts, "INSTAGRAM_ACCOUNTS_FILE", path), patch.dict(
                os.environ,
                {
                    "IG_USERNAME": "legacy-user",
                    "IG_PASSWORD": "legacy-password",
                    "IG_SESSION_ID": "legacy-session",
                },
            ):
                accounts = instagram_accounts.load_instagram_accounts()

        self.assertEqual(accounts, [])


if __name__ == "__main__":
    unittest.main()
