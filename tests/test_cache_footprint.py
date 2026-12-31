"""Offline CLI checks with synthetic data only."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / "tools" / "cache_footprint.py"
A, B, C = ("a" * 64, "b" * 64, "c" * 64)
PRIVATE = "synthetic-private-value"
CANDIDATES = "module,cache_key\n"
INVENTORY = "module,cache_key,suffix,size_bytes,raw_bytes\n"
HITS = "module,cache_key,kind,hit_count\n"
PV = "module,cache_key,suffix,pv\n"


class CacheFootprintTests(unittest.TestCase):
    def invoke(self, *, failure=False, **tables):
        with tempfile.TemporaryDirectory() as directory:
            command = [sys.executable, "-I", "-B", str(TOOL)]
            for name, text in tables.items():
                path = Path(directory) / f"{PRIVATE}-{name}.csv"
                if text is not None:
                    path.write_text(text, encoding="utf-8-sig")
                command.extend(["--" + name.replace("_", "-"), str(path)])
            result = subprocess.run(command, capture_output=True, text=True, check=False)
        for marker in (PRIVATE, A, B, C, directory):
            self.assertNotIn(marker, result.stdout + result.stderr)
        if failure:
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertNotIn("Traceback", result.stderr)
            return None
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def test_formats_replay_and_lookups_are_independent(self):
        data = self.invoke(
            candidates=CANDIDATES + f"{PRIVATE},{A}\n",
            inventory=INVENTORY
            + f"{PRIVATE},{A},.olean.zst,12,48\n{PRIVATE},{A},.oleanz,8,48\n"
            + f"{PRIVATE},{A},.olean,52,\n{PRIVATE},{A},.leck.tar.zst,28,\n{PRIVATE},{A},.leck.tar.gz,36,\n",
            ci_hits=HITS + f"{PRIVATE},{A},olean,9\n{PRIVATE},{A},leck_record,2\n",
            oss_pv=PV + f"{PRIVATE},{A},.oleanz,3\n{PRIVATE},{A},.leck.tar.zst,4\n",
        )
        inventory = data["inventory"]
        self.assertEqual(inventory[".olean.zst"]["raw_per_stored"], 4)
        self.assertEqual(inventory[".oleanz"]["raw_per_stored"], 6)
        self.assertEqual(inventory[".olean"]["size_bytes"], 52)
        self.assertEqual(inventory[".leck.tar.zst"]["size_bytes"], 28)
        self.assertEqual(inventory[".leck.tar.gz"]["size_bytes"], 36)
        self.assertEqual(data["ci_hits"]["olean"]["hit_count"], 9)
        self.assertEqual(data["ci_hits"]["leck_record"]["hit_count"], 2)
        self.assertEqual(data["oss_pv"][".oleanz"]["pv"], 3)
        self.assertEqual(data["oss_pv"][".leck.tar.zst"]["pv"], 4)
        self.assertIsNone(data["oss_pv"][".olean.zst"]["pv"])

    def test_only_exact_versions_and_modules_match(self):
        data = self.invoke(
            candidates=CANDIDATES + f"X,{A}\nY,{B}\nZ,\nT,{C[:12]}\n",
            inventory=INVENTORY + f"X,{B},.oleanz,99,\nY,{A},.oleanz,88,\nZ,,.oleanz,77,\nT,{C[:12]},.oleanz,66,\n",
            ci_hits=HITS + f"X,{B},olean,5\nY,{B},olean,0\n",
            oss_pv=PV + f"X,{C},.oleanz,6\nY,{B},.oleanz,\n",
        )
        self.assertEqual(data["candidate_modules"], 4)
        self.assertEqual(data["unresolved_modules"], 2)
        self.assertIsNone(data["inventory"][".oleanz"]["size_bytes"])
        self.assertEqual(data["ci_hits"]["olean"]["hit_count"], 0)
        self.assertEqual(data["ci_hits"]["olean"]["unknown_modules"], 3)
        self.assertIsNone(data["oss_pv"][".oleanz"]["pv"])

    def test_conflicting_candidates_and_reused_keys(self):
        data = self.invoke(
            candidates=CANDIDATES + f"X,{A}\nX,{B}\nY,{C}\nZ,{C}\n",
            inventory=INVENTORY + f"X,{A},.olean,12,\nY,{C},.olean,8,\n",
        )
        self.assertEqual(data["unresolved_modules"], 3)
        self.assertEqual(data["inventory"][".olean"]["unknown_modules"], 3)
        self.assertIsNone(data["ci_hits"])
        self.assertIsNone(data["oss_pv"])

    def test_ambiguous_module_still_counts_as_an_owner_of_a_shared_key(self):
        data = self.invoke(
            candidates=CANDIDATES + f"X,{A}\nX,{B}\nY,{B}\nZ,{C}\n",
            inventory=INVENTORY + f"Y,{B},.oleanz,50,100\nZ,{C},.oleanz,10,20\n",
        )
        self.assertEqual(data["unresolved_modules"], 2)
        stats = data["inventory"][".oleanz"]
        self.assertEqual(stats["known_modules"], 1)
        self.assertEqual(stats["paired_size_bytes"], 10)
        self.assertEqual(stats["paired_raw_bytes"], 20)

    def test_duplicate_measurements_are_unknown_only_in_their_group(self):
        data = self.invoke(
            candidates=CANDIDATES + f"X,{A}\nX,{A}\n",
            inventory=INVENTORY + f"X,{A},.oleanz,9,20\nX,{A},.oleanz,8,20\nX,{A},.olean.zst,10,20\n",
            ci_hits=HITS + f"X,{A},olean,2\n" * 2,
            oss_pv=PV + f"X,{A},.oleanz,1\nX,{A},.oleanz,3\n",
        )
        self.assertEqual(data["candidate_modules"], 1)
        self.assertEqual(data["inventory"][".olean.zst"]["size_bytes"], 10)
        self.assertIsNone(data["inventory"][".oleanz"]["size_bytes"])
        self.assertIsNone(data["inventory"][".oleanz"]["raw_per_stored"])
        self.assertEqual(data["ci_hits"]["olean"]["duplicate_modules"], 1)
        self.assertIsNone(data["ci_hits"]["olean"]["hit_count"])
        self.assertIsNone(data["oss_pv"][".oleanz"]["pv"])

    def test_compression_only_uses_paired_rows_and_weights_by_bytes(self):
        data = self.invoke(
            candidates=CANDIDATES + f"X,{A}\nY,{B}\nZ,{C}\n",
            inventory=INVENTORY + f"X,{A},.oleanz,10,30\nY,{B},.oleanz,30,150\nZ,{C},.oleanz,80,\n",
        )
        stats = data["inventory"][".oleanz"]
        self.assertEqual(stats["size_bytes"], 120)
        self.assertEqual(stats["paired_modules"], 2)
        self.assertEqual(stats["paired_size_bytes"], 40)
        self.assertEqual(stats["paired_raw_bytes"], 180)
        self.assertEqual(stats["raw_per_stored"], 4.5)

    def test_no_raw_column_and_empty_optional_table(self):
        data = self.invoke(
            candidates=CANDIDATES + f"X,{A}\n",
            inventory="module,cache_key,suffix,size_bytes\n" + f"X,{A},.olean.zst,1\n",
            oss_pv=PV,
        )
        self.assertEqual(data["inventory"][".olean.zst"]["size_bytes"], 1)
        self.assertIsNone(data["inventory"][".olean.zst"]["raw_per_stored"])
        self.assertEqual(data["oss_pv"][".olean.zst"]["unknown_modules"], 1)

    def test_invalid_inputs_never_echo_values_or_paths(self):
        for table in (
            None,
            f"{PRIVATE},cache_key,suffix,size_bytes\n",
            "module,cache_key,suffix,size_bytes,size_bytes\n",
            INVENTORY + f"X,{A},{PRIVATE},5,\n",
            INVENTORY + f"X,{A},.oleanz,{PRIVATE},\n",
            INVENTORY + f"X,{A},.oleanz,0,10\n",
            INVENTORY + f"X,{A},.oleanz,-1,10\n",
            INVENTORY + f"X,{A},.oleanz,5,10,{PRIVATE}\n",
        ):
            self.invoke(candidates=CANDIDATES + f"X,{A}\n", inventory=table, failure=True)


if __name__ == "__main__":
    unittest.main()
