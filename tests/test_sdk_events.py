import json
import unittest
from pathlib import Path

from featurevisor import create_featurevisor


FIXTURE = json.loads((Path(__file__).resolve().parents[1] / "conformance" / "sdk-events.json").read_text())


def unordered(details):
    """Event details with their lists sorted, since key order differs across platforms."""
    copy = json.loads(json.dumps(details))
    for field in ("keys", "features", "variables", "segments"):
        if isinstance(copy.get(field), list):
            copy[field] = sorted(copy[field])
    if isinstance(copy.get("sections"), dict):
        copy["sections"] = {key: sorted(entries) for key, entries in copy["sections"].items()}
    return copy


class SDKEventsConformanceTests(unittest.TestCase):
    """Runs conformance/sdk-events.json: the keys of context_set and the segments of datafile_set."""

    def test_fixture_version(self) -> None:
        self.assertEqual(FIXTURE["kind"], "featurevisor.sdk-events")
        self.assertEqual(FIXTURE["schemaVersion"], 1)

    def test_context_set_keys(self) -> None:
        for case in FIXTURE["contextCases"]:
            with self.subTest(case=case["name"]):
                root = create_featurevisor({"context": case["context"], "logLevel": "fatal"})
                child = root.spawn(case.get("childContext") or {})
                events = []
                root.on("context_set", events.append)
                child.on("context_set", events.append)
                for index, operation in enumerate(case["operations"]):
                    events.clear()
                    target = child if operation["target"] == "child" else root
                    target.set_context(operation["context"], operation["replace"])
                    self.assertEqual([unordered(event) for event in events], [unordered(operation["expect"])], f"operation {index}")

    def test_datafile_set_segments(self) -> None:
        for case in FIXTURE["datafileCases"]:
            with self.subTest(case=case["name"]):
                options = {"logLevel": "fatal"}
                if case.get("initial"):
                    options["datafile"] = json.dumps(case["initial"]["datafile"])
                f = create_featurevisor(options)
                events = []
                f.on("datafile_set", events.append)
                for index, operation in enumerate(case["operations"]):
                    events.clear()
                    self.assertTrue(f.set_datafile(json.dumps(operation["datafile"]), operation["replace"]))
                    self.assertEqual([unordered(event) for event in events], [unordered(operation["expect"])], f"operation {index}")


class ContextSetKeysTests(unittest.TestCase):
    def test_python_values(self) -> None:
        account = {"plan": "pro"}
        f = create_featurevisor({"context": {"age": 30, "account": account, "beta": True}, "logLevel": "fatal"})
        keys = []
        f.on("context_set", lambda details: keys.append(details["keys"]))

        # An int and a float holding the same number, and an equal dict, keep their values.
        f.set_context({"age": 30.0, "account": {"plan": "pro"}})
        # A bool is never a number.
        f.set_context({"beta": 1})
        # The same dict given again may have been changed in place.
        nested = {"plan": "pro"}
        f.set_context({"account": nested})
        nested["plan"] = "basic"
        f.set_context({"account": nested})
        # So may the stored context given back.
        stored = f.get_context()
        stored["country"] = "nl"
        f.set_context(stored)

        self.assertEqual(keys[0], [])
        self.assertEqual(keys[1], ["beta"])
        self.assertEqual(keys[3], ["account"])
        self.assertEqual(sorted(keys[4]), ["account", "age", "beta", "country"])

    def test_keys_only_for_someone_who_reads_them(self) -> None:
        diagnostics = []
        f = create_featurevisor({"logLevel": "debug", "onDiagnostic": diagnostics.append})
        f.set_context({"country": "nl"})
        context_set = [diagnostic for diagnostic in diagnostics if diagnostic["code"] == "context_set"]
        self.assertEqual(context_set[0]["details"]["keys"], ["country"])

        quiet = create_featurevisor({"logLevel": "fatal"})
        details = []
        quiet.set_context({"country": "nl"})
        quiet.on("context_set", details.append)
        quiet.set_context({"country": "de"})
        self.assertEqual(details[0]["keys"], ["country"])


if __name__ == "__main__":
    unittest.main()
