"""Nothing private reaches the stream: agent/chatter.py redact (what goes to the model and
what it answers) and agent/say.py redact (the last filter before overlay, voice and chat).
The secrets used here are made up and live in a temporary directory."""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent import chatter, say

SECRET = "hunter2-rcon-pass"


class Redact(unittest.TestCase):
    redact = staticmethod(chatter.redact)
    module = chatter

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="factorio-secrets-"))
        (self.dir / "rcon-password").write_text(SECRET + "\n")
        self.patch = mock.patch.object(self.module, "SECRETS", self.dir)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    def clean(self, text, *private):
        out = self.redact(text)
        for p in private:
            self.assertNotIn(p, out, f"{p!r} survived in {out!r}")
        return out

    def test_secret_file_contents(self):
        self.clean(f"the password is {SECRET}, ok", SECRET)

    def test_ipv4(self):
        self.clean("server at 192.168.10.20:34197", "192.168.10.20")

    def test_keeps_game_words(self):
        text = "鉄板を 30 枚、iron-plate at (8,-24), evolution 0.123"
        self.assertEqual(self.redact(text), text)


class ChatterRedact(Redact):
    def test_email(self):
        self.clean("mail me at someone.name+tag@example.co.jp please", "someone.name", "example.co.jp")

    def test_home_path(self):
        self.clean("see /home/someone/.t3/projects/factorio/secrets/rcon-password", "/home/someone", "someone")

    def test_token(self):
        token = "sk_live_" + "a1B2c3D4" * 5
        self.clean(f"key {token} here", token)

    def test_stream_key(self):
        self.clean("stream key abcd-1234-efgh-5678-ijkl", "abcd-1234-efgh-5678-ijkl")

    @unittest.expectedFailure
    def test_stream_key_in_capitals(self):
        """Known gap (docs/review.md): the stream-key pattern is lower case only."""
        self.clean("stream key ABCD-1234-EFGH-5678-IJKL", "ABCD-1234-EFGH-5678-IJKL")

    @unittest.expectedFailure
    def test_one_value_of_a_multi_line_secret_file(self):
        """Known gap (docs/review.md): a secret file is matched as a whole, so a single value
        from an env- or JSON-style file passes when it is said on its own."""
        (self.dir / "obs.env").write_text("OBS_HOST=localhost\nOBS_PASSWORD=pa55word-xyz\n")
        self.clean("the obs password is pa55word-xyz", "pa55word-xyz")

    @unittest.expectedFailure
    def test_other_absolute_paths(self):
        """Known gap (docs/review.md): only /home/ and ~/ paths are hidden."""
        self.clean("written to /tmp/claude-1000/someone/scratch.txt", "/tmp/claude-1000")

    def test_a_directory_in_secrets_never_lets_text_through(self):
        (self.dir / "sub").mkdir()
        try:
            out = self.redact(f"pw {SECRET}")
        except OSError:
            return   # fails closed: chatter.main logs the error and says nothing
        self.assertNotIn(SECRET, out)


class SayRedact(Redact):
    redact = staticmethod(say.redact)
    module = say

    @unittest.expectedFailure
    def test_email(self):
        """Known gap (docs/review.md): say.redact, the last filter before the stream (overlay,
        voice and game chat, used by narrator_speech for every line), has no e-mail pattern."""
        self.clean("mail someone@example.com", "someone@example.com")

    @unittest.expectedFailure
    def test_home_path(self):
        """Known gap (docs/review.md): ...nor a path pattern."""
        self.clean("see /home/someone/projects", "/home/someone")


if __name__ == "__main__":
    unittest.main()
