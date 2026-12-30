import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_DIR = REPO_ROOT / "delx-mcp-server"


class DependencyHygieneTests(unittest.TestCase):
    def test_unused_orjson_not_pinned(self) -> None:
        """Keep the unused optional serializer out of the server dependency set."""
        req_in = (SERVER_DIR / "requirements.in").read_text(encoding="utf-8")
        req_txt = (SERVER_DIR / "requirements.txt").read_text(encoding="utf-8")
        self.assertNotIn("orjson", req_in.lower())
        self.assertNotIn("orjson", req_txt.lower())


if __name__ == "__main__":
    unittest.main()
