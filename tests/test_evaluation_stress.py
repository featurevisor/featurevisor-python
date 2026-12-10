"""Every part of the evaluation contract at once on several threads, with each call's observations checked:
getters, bulk reads, children, package evaluations and validations, while modules with observers that raise
come and go and the datafile, context and sticky values change."""

from __future__ import annotations

import collections
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_evaluation_contract import datafile  # noqa: E402

from featurevisor import create_featurevisor  # noqa: E402
from featurevisor.schemas import create_schemas  # noqa: E402


def schema_datafile(revision: str) -> dict[str, Any]:
    base = datafile(revision)
    base["schemas"] = {
        "signUp": {
            "hash": "s1", "type": "object", "required": ["email"],
            "properties": {"email": {"type": "string", "minLength": 3,
                                     "mutations": [{"key": "paid", "conditions": [{"feature": "paid"}],
                                                    "operations": [{"op": "set", "path": ["minLength"], "value": 5}]}]}},
        },
    }
    return base


class Stress(unittest.TestCase):
    def test_everything_at_once_with_exact_sources(self) -> None:
        errors: list[BaseException] = []
        diagnostics: collections.Counter[str] = collections.Counter()
        records: list[tuple[str, Any, str, str, str]] = []
        rec_lock = threading.Lock()

        f = create_featurevisor({
            "datafile": schema_datafile("1"), "logLevel": "error", "context": {"userId": "user-1"},
            "onDiagnostic": lambda d: diagnostics.update([d["code"]]),
        })

        def record(evaluation, options):
            context = options["context"] or {}
            with rec_lock:
                records.append((context.get("thread"), context.get("call"), evaluation["type"],
                                str(evaluation.get("key")), options["source"]))

        def before(options):
            return {**options, "context": {**options["context"], "region": "eu"}}

        f.add_module({"name": "recorder", "observeEvaluation": record, "beforeEvaluation": before,
                      "afterEvaluation": lambda e, o: e})
        api: dict[str, Any] = {}
        f.add_module({"name": "api", "setup": api.update})
        schemas = create_schemas(f)
        stop = threading.Event()
        calls: dict[str, int] = collections.Counter()

        def guard(name, work):
            def run():
                n = 0
                try:
                    while not stop.is_set():
                        n += 1
                        work(name, n)
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)
                calls[name] = n
            return threading.Thread(target=run, name=name)

        def getters(name, n):
            ctx = {"thread": name, "call": n, "userId": "user-1"}
            assert f.is_enabled("checkout", ctx) is True
            assert f.get_variation("plain", ctx) == "treatment"
            assert f.get_variable("plain", "limit", ctx) == 5
            assert f.get_variable("gated", ctx) == "on"
            assert f.is_enabled("twice", {**ctx, "country": "nl"}) is True

        def bulk(name, n):
            ctx = {"thread": name, "call": n, "userId": "user-1"}
            result = f.get_feature_evaluations(ctx, ["paid", "plain", "checkout"])
            assert result["checkout"]["enabled"] is True, result
            child = f.spawn({"thread": name, "call": n, "userId": "user-3"})
            child.set_context({"extra": n})
            child.set_sticky_features({"zzz": {"enabled": True}})
            child.get_variable_evaluations({}, ["theme", "gated"])

        def package(name, n):
            ctx = {"thread": name, "call": n}
            evaluation = api["evaluate"]({"type": "test", "key": "first", "context": ctx},
                                         lambda scope: {"reason": "answered",
                                                        "details": scope.match_conditions([{"feature": "paid"}])})
            assert evaluation["reason"] == "answered" and evaluation["details"] is True, evaluation
            assert api["read"]({"type": "test", "key": "first", "context": ctx},
                               lambda scope: scope.match_conditions([{"feature": "paid"}])) is True
            result = schemas.validate("signUp", {"email": "abcd"}, ctx)
            assert not result.valid and [i.code for i in result.issues] == ["minLength"], result.issues

        def churn(name, n):
            remove = f.add_module({"name": f"thrower-{n}", "observeEvaluation": lambda e, o: 1 / 0,
                                   "afterEvaluation": lambda e, o: e})
            f.set_datafile(schema_datafile(str(n % 3)), True)
            f.set_context({"userId": "user-1", "n": n})
            f.set_sticky_variables({"other": n})
            if remove:
                remove()
            f.set_datafile(schema_datafile("1"))
            f.remove_module("nope")

        interval = sys.getswitchinterval()
        sys.setswitchinterval(1e-5)
        try:
            threads = [guard("g1", getters), guard("g2", getters), guard("b1", bulk), guard("p1", package),
                       guard("c1", churn)]
            for thread in threads:
                thread.start()
            time.sleep(3)
            stop.set()
            for thread in threads:
                thread.join(20)
        finally:
            sys.setswitchinterval(interval)

        self.assertEqual(errors, [])
        self.assertTrue(set(diagnostics) <= {"module_observer_error"}, diagnostics)

        by_call: dict[tuple[str, int], list[tuple[str, str, str]]] = collections.defaultdict(list)
        for thread, call, type_, key, source in records:
            if thread is None:
                continue
            by_call[(thread, call)].append((type_, key, source))
        # Every observation of a getter thread is application or dependency, never bulk.
        for (thread, call), seen in by_call.items():
            sources = {source for _, _, source in seen}
            if thread.startswith("g") or thread.startswith("p"):
                self.assertNotIn("bulk", sources, (thread, call, seen))
        # A complete getter call is observed as expected, each application read once.
        for (thread, call), seen in by_call.items():
            if not thread.startswith("g") or call >= calls[thread]:
                continue
            app = sorted(item for item in seen if item[2] == "application")
            self.assertEqual(app, sorted([("flag", "checkout", "application"), ("variation", "plain", "application"),
                                          ("variable", "plain", "application"), ("variable", "gated", "application"),
                                          ("flag", "twice", "application")]), (thread, call, seen))
        for (thread, call), seen in by_call.items():
            if not thread.startswith("b") or call >= calls[thread]:
                continue
            top = sorted(item for item in seen if item[2] != "dependency")
            self.assertEqual(top, sorted([("flag", "paid", "bulk"), ("flag", "plain", "bulk"), ("variation", "plain", "bulk"),
                                          ("variable", "plain", "bulk"), ("flag", "checkout", "bulk"),
                                          ("variable", "theme", "bulk"), ("variable", "gated", "bulk")]), (thread, call, seen))
        for (thread, call), seen in by_call.items():
            if not thread.startswith("p") or call >= calls[thread]:
                continue
            top = sorted(item for item in seen if item[2] != "dependency")
            self.assertEqual(top, [("schema", "signUp", "application"), ("test", "first", "application")], (thread, call, seen))
            # paid, read by the package's evaluation, its read and the validation's mutation, each its own requester.
            self.assertEqual([item for item in seen if item[2] == "dependency"].count(("flag", "paid", "dependency")), 3,
                             (thread, call, seen))
        # Every thread, the writer most of all, ran often enough for the rounds above to mean something.
        self.assertTrue(all(calls[name] >= 50 for name in ("g1", "g2", "b1", "p1", "c1")), dict(calls))


if __name__ == "__main__":
    unittest.main()
