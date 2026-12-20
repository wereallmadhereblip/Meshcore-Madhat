import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import madhat


class Fnb58EnergyTests(unittest.TestCase):
    def test_bank_wh_capacity_and_percentage_calculation(self):
        self.assertEqual(madhat.FNB58_BANK_WH, 38.3)

        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_file = Path(tmp_dir) / "fnb58_energy.json"
            temp_file.write_text(
                json.dumps({
                    "day_key": "2026-12-20",
                    "bank_remaining_wh": 8.043,
                    "bank_pct": 21.0,
                    "daily_wh": 10.0,
                    "daily_mah": 2000.0,
                    "total_wh": 50.0,
                    "total_mah": 10000.0,
                }),
                encoding="utf-8",
            )
            with (
                patch.object(madhat, "FNB58_STATE_FILE", temp_file),
                patch.dict(madhat.fnb58_state, {}, clear=True),
            ):
                madhat._load_fnb58_energy()
                self.assertEqual(madhat.fnb58_state.get("bank_pct"), 21.0)
                self.assertAlmostEqual(madhat.fnb58_state.get("bank_remaining_wh"), 8.043, places=3)
                self.assertEqual(madhat.fnb58_state.get("bank_wh"), 38.3)

    def test_parse_fnb58_data_units_and_scaling(self):
        # 5.067V (50670), 0.9534A (9534), 4.831W (48310)
        v_bytes = (50670).to_bytes(4, "little")
        a_bytes = (9534).to_bytes(4, "little")
        w_bytes = (48310).to_bytes(4, "little")
        raw_pkt = bytes([0xAA, 0x04, 12]) + v_bytes + a_bytes + w_bytes + bytes([0x00])

        parsed = madhat._parse_fnb58_data(raw_pkt)
        self.assertAlmostEqual(parsed.get("v"), 5.067, places=3)
        self.assertAlmostEqual(parsed.get("a"), 0.9534, places=4)
        self.assertAlmostEqual(parsed.get("w"), 4.831, places=3)


if __name__ == "__main__":
    unittest.main()
