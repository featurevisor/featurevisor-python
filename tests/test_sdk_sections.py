import json
import unittest
from pathlib import Path

from featurevisor import create_featurevisor


FIXTURE = json.loads((Path(__file__).resolve().parents[1] / "conformance" / "sdk-sections.json").read_text())


def datafile_of(value):
    return value if isinstance(value, str) else json.dumps(value)


class SDKSectionsConformanceTests(unittest.TestCase):
    """Runs conformance/sdk-sections.json: sections change no evaluation, and modules read them by entry."""

    def test_fixture_version(self) -> None:
        self.assertEqual(FIXTURE["kind"], "featurevisor.sdk-sections")
        self.assertEqual(FIXTURE["schemaVersion"], 1)

    def test_sections_change_no_evaluation(self) -> None:
        for case in FIXTURE["evaluationCases"]:
            with self.subTest(case=case["name"]):
                f = create_featurevisor({"datafile": datafile_of(case["datafile"]), "context": case.get("context", {}), "logLevel": "fatal"})
                for _ in range(2):
                    for result in case["results"]:
                        method, args = result["method"], result["args"]
                        if method == "isEnabled":
                            actual = f.is_enabled(args[0])
                        elif method == "getVariation":
                            actual = f.get_variation(args[0])
                        else:
                            actual = f.get_variable(*args)
                        self.assertEqual(actual, result["value"], f"{method} {args}")

    def test_sections_carry_through_merge_and_replace(self) -> None:
        for case in FIXTURE["carriageCases"]:
            with self.subTest(case=case["name"]):
                f = create_featurevisor({"datafile": datafile_of(case["initial"]["datafile"]), "logLevel": "fatal"})
                api = {}
                f.add_module({"name": "sections", "setup": lambda module_api: api.update(module_api)})
                events = []
                f.on("datafile_set", lambda details: events.append(details))
                self._expect(api, case["expectInitial"], None)
                for operation in case["operations"]:
                    self.assertEqual(operation["action"], "setDatafile")
                    f.set_datafile(datafile_of(operation["datafile"]), operation["replace"])
                    self._expect(api, operation["expect"], events[-1])

    def _expect(self, api, expected, details) -> None:
        if "sections" in expected:
            self.assertEqual(set(details["sections"]), set(expected["sections"]))
            for name, keys in expected["sections"].items():
                self.assertEqual(sorted(details["sections"][name]), sorted(keys), name)
        for section, keys in expected.get("entryKeys", {}).items():
            self.assertEqual(sorted(api["get_entry_keys"](section)), sorted(keys), section)
        for entry in expected.get("entries", []):
            self.assertEqual(api["get_entry"](entry["section"], entry["key"]), entry["value"], entry)

    def test_a_datafile_given_as_a_dict_keeps_sections_and_returns_them(self) -> None:
        datafile = {"schemaVersion": "4", "revision": "1", "segments": {}, "features": {}, "variables": {},
                    "schemas": {"signUp": {"hash": "s1", "type": "object"}}, "note": "kept"}
        f = create_featurevisor({"datafile": datafile, "logLevel": "fatal"})
        api = {}
        f.add_module({"name": "sections", "setup": lambda module_api: api.update(module_api)})
        self.assertEqual(api["getEntryKeys"]("schemas"), ["signUp"])
        self.assertEqual(api["getEntryKeys"]("note"), [])
        self.assertEqual(api["getEntryKeys"]("features"), [])
        stored = f.datafile.get_datafile()
        self.assertEqual(stored["note"], "kept")
        self.assertIn("signUp", stored["schemas"])


if __name__ == "__main__":
    unittest.main()
