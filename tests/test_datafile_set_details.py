import json
import unittest

from featurevisor import create_featurevisor


def datafile(revision, country="nl", **extra):
    value = {
        "schemaVersion": "4",
        "revision": revision,
        "segments": {
            "netherlands": {"conditions": {"attribute": "country", "operator": "equals", "value": country}},
            "benelux": {"conditions": ["netherlands"]},
        },
        "features": {
            "checkout": {"hash": "checkout-1", "bucketBy": "userId", "conditions": "benelux",
                         "traffic": [{"key": "all", "conditions": "*", "percentage": 100000}]},
            "payments": {"hash": "payments-1", "bucketBy": "userId", "conditions": {"feature": "checkout"},
                         "traffic": [{"key": "all", "conditions": "*", "percentage": 100000}]},
            "simple": {"hash": "simple-1", "bucketBy": "userId",
                       "traffic": [{"key": "all", "conditions": "*", "percentage": 100000}]},
        },
        "variables": {},
    }
    value.update(extra)
    return json.dumps(value)


def keeps_index(f):
    """Whether the instance kept a dependency index, the work a skipped update leaves out."""
    return f.datafile.dependency_index is not None


def sorted_details(details):
    return {**details, **{key: sorted(details[key]) for key in ("features", "variables", "segments")}}


class DatafileSetDetailsTests(unittest.TestCase):
    """datafile_set details are worked out only when a listener or an info diagnostic receiver reads them."""

    def test_an_update_nobody_reads_still_applies_and_reports_nothing(self) -> None:
        diagnostics = []
        f = create_featurevisor({"datafile": datafile("1"), "logLevel": "warn", "onDiagnostic": diagnostics.append})
        context = {"userId": "user-4", "country": "be"}
        self.assertFalse(f.is_enabled("payments", context))
        self.assertTrue(f.set_datafile(datafile("2", "be")))
        self.assertTrue(f.set_datafile(datafile("3", "be", features={})))
        self.assertTrue(f.is_enabled("payments", context))
        self.assertEqual(f.get_revision(), "3")
        self.assertEqual(diagnostics, [])
        self.assertFalse(keeps_index(f))

    def test_a_late_listener_receives_what_a_fresh_instance_would(self) -> None:
        quiet = create_featurevisor({"datafile": datafile("1"), "logLevel": "fatal"})
        listening = create_featurevisor({"datafile": datafile("1"), "logLevel": "fatal"})
        always = []
        listening.on("datafile_set", always.append)
        for f in (quiet, listening):
            f.set_datafile(datafile("2", "de"))
            f.set_datafile(datafile("3", "be"), True)
            f.set_datafile(datafile("4", "be", segments={}, features={}))
        late = []
        quiet.on("datafile_set", late.append)
        for f in (quiet, listening):
            f.set_datafile(datafile("5", "lu"))
        self.assertEqual(len(late), 1)
        self.assertEqual(sorted_details(late[0]), sorted_details(always[-1]))
        self.assertEqual(sorted(late[0]["features"]), ["checkout", "payments"])
        self.assertEqual(late[0]["segments"], ["netherlands"])

    def test_set_log_level_info_brings_the_diagnostic_back(self) -> None:
        diagnostics = []
        f = create_featurevisor({"datafile": datafile("1"), "logLevel": "warn", "onDiagnostic": diagnostics.append})
        f.set_datafile(datafile("2", "de"))
        f.set_log_level("info")
        f.set_datafile(datafile("3", "be"))
        self.assertEqual([diagnostic["code"] for diagnostic in diagnostics], ["datafile_set"])
        self.assertEqual(diagnostics[0]["details"]["previousRevision"], "2")
        self.assertEqual(sorted(diagnostics[0]["details"]["features"]), ["checkout", "payments"])

    def test_a_childs_listener_and_module_subscriptions_count(self) -> None:
        f = create_featurevisor({"datafile": datafile("1"), "logLevel": "fatal"})
        child = f.spawn({"country": "be"})
        events = []
        stop = child.on("datafile_set", events.append)
        f.set_datafile(datafile("2", "be"))
        self.assertEqual(len(events), 1)
        self.assertTrue(keeps_index(f))
        stop()
        f.set_datafile(datafile("3", "de"))
        self.assertEqual(len(events), 1)
        self.assertFalse(keeps_index(f))

        api = {}
        f.add_module({"name": "details-test", "setup": api.update})
        warn, info = [], []
        stop_warn = api["on_diagnostic"](warn.append, {"logLevel": "warn"})
        f.set_datafile(datafile("4", "be"))
        self.assertEqual(warn, [])
        self.assertFalse(keeps_index(f))
        stop_info = api["on_diagnostic"](info.append, {"logLevel": "info"})
        f.set_datafile(datafile("5", "de"))
        self.assertEqual([diagnostic["code"] for diagnostic in info], ["datafile_set"])
        self.assertTrue(keeps_index(f))
        stop_info()
        stop_warn()
        f.set_datafile(datafile("6", "be"))
        self.assertEqual(len(info), 1)
        self.assertFalse(keeps_index(f))


if __name__ == "__main__":
    unittest.main()
