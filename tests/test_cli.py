from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import MagicMock, patch

from open_sport_api.__main__ import main


class ZeppCliConfigTests(unittest.TestCase):
    def test_import_zepp_uses_configured_source(self) -> None:
        connection = MagicMock()
        context = MagicMock()
        context.__enter__.return_value = connection

        with (
            patch.dict(os.environ, {"ZEPP_SOURCE": "root@example:/home/fit/zepp"}, clear=True),
            patch.object(sys, "argv", ["open_sport_api", "import-zepp"]),
            patch("open_sport_api.__main__.load_dotenv_file"),
            patch("open_sport_api.__main__.connect", return_value=context),
            patch("open_sport_api.__main__.init_db"),
            patch(
                "open_sport_api.__main__.import_zepp",
                return_value={"inserted": 0, "updated": 0, "skipped": 0, "warnings": 0},
            ) as import_zepp,
        ):
            main()

        import_zepp.assert_called_once_with(
            connection,
            "root@example:/home/fit/zepp",
            inbox="data/inbox/zepp",
            new_only=True,
        )

    def test_command_line_source_overrides_configured_source(self) -> None:
        connection = MagicMock()
        context = MagicMock()
        context.__enter__.return_value = connection

        with (
            patch.dict(os.environ, {"ZEPP_SOURCE": "root@configured:/zepp"}, clear=True),
            patch.object(
                sys,
                "argv",
                ["open_sport_api", "import-zepp", "--source", "root@override:/zepp"],
            ),
            patch("open_sport_api.__main__.load_dotenv_file"),
            patch("open_sport_api.__main__.connect", return_value=context),
            patch("open_sport_api.__main__.init_db"),
            patch(
                "open_sport_api.__main__.import_zepp",
                return_value={"inserted": 0, "updated": 0, "skipped": 0, "warnings": 0},
            ) as import_zepp,
        ):
            main()

        self.assertEqual(import_zepp.call_args.args[1], "root@override:/zepp")
        self.assertTrue(import_zepp.call_args.kwargs["new_only"])

    def test_all_disables_new_only(self) -> None:
        connection = MagicMock()
        context = MagicMock()
        context.__enter__.return_value = connection

        with (
            patch.dict(os.environ, {"ZEPP_SOURCE": "root@configured:/zepp"}, clear=True),
            patch.object(sys, "argv", ["open_sport_api", "import-zepp", "--all"]),
            patch("open_sport_api.__main__.load_dotenv_file"),
            patch("open_sport_api.__main__.connect", return_value=context),
            patch("open_sport_api.__main__.init_db"),
            patch(
                "open_sport_api.__main__.import_zepp",
                return_value={"inserted": 0, "updated": 0, "skipped": 0, "warnings": 0},
            ) as import_zepp,
        ):
            main()

        self.assertFalse(import_zepp.call_args.kwargs["new_only"])

    def test_import_zepp_requires_source_when_not_configured(self) -> None:
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(sys, "argv", ["open_sport_api", "import-zepp"]),
            patch("open_sport_api.__main__.load_dotenv_file"),
            self.assertRaises(SystemExit) as raised,
        ):
            main()

        self.assertEqual(raised.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
