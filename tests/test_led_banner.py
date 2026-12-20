import unittest
import madhat


class LedBannerTokenizationTests(unittest.TestCase):
    def test_tokenize_channel_message(self):
        msg = "[#public] FRY: @[Merlin] got you"
        toks = madhat._tokenize_led_text(msg)
        self.assertEqual(len(toks), 5)
        # Channel -> Blue
        self.assertEqual(toks[0], ("[#public]", (59, 130, 246)))
        # Sender -> Red
        self.assertEqual(toks[1], ("FRY:", (248, 113, 113)))
        # Mention -> Purple
        self.assertEqual(toks[2], ("@[Merlin]", (192, 132, 252)))
        # Body words -> White
        self.assertEqual(toks[3], ("got", (248, 250, 252)))
        self.assertEqual(toks[4], ("you", (248, 250, 252)))

    def test_tokenize_dm_message(self):
        msg = "Alice: @bob hello"
        toks = madhat._tokenize_led_text(msg)
        self.assertEqual(toks[0], ("Alice:", (248, 113, 113)))
        self.assertEqual(toks[1], ("@bob", (192, 132, 252)))
        self.assertEqual(toks[2], ("hello", (248, 250, 252)))

    def test_tokenize_plain_message(self):
        msg = "System test alert"
        toks = madhat._tokenize_led_text(msg, default_color=(74, 222, 128))
        self.assertEqual(toks[0], ("System", (74, 222, 128)))
        self.assertEqual(toks[1], ("test", (74, 222, 128)))
        self.assertEqual(toks[2], ("alert", (74, 222, 128)))


if __name__ == "__main__":
    unittest.main()
