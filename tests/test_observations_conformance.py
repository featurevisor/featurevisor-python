import json
import unittest
from pathlib import Path
from typing import Any

from featurevisor import create_featurevisor
from featurevisor.conditions import MISSING

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "conformance" / "sdk-observations.json").read_text())

# The module behaviours this runner can build, by phase.
KNOWN = {
    "beforeEvaluation": {"context", "throwFor", "featureKey"},
    "afterEvaluation": {"type", "set", "throwFor"},
    "bucketKey": {"throws"},
    "observeEvaluation": {"throws"},
}


def refuse_unknown(spec: dict[str, Any]) -> None:
    """Refuses a module that names a phase or a part this runner cannot build, so a fixture that grows fails clearly."""
    for phase, parts in spec.items():
        if phase not in KNOWN:
            raise ValueError(f"Unknown module phase {phase}")
        for part in parts:
            if part not in KNOWN[phase]:
                raise ValueError(f"Unknown {phase} part {part}")


def module_of(spec: dict[str, Any], index: int) -> dict[str, Any]:
    """A module that behaves as the fixture describes it."""
    module: dict[str, Any] = {"name": f"case-module-{index}"}
    before = spec.get("beforeEvaluation")
    if before is not None:
        def before_evaluation(options: dict[str, Any]) -> dict[str, Any]:
            throw_for = before.get("throwFor")
            feature_key = options.get("featureKey")
            key = feature_key if feature_key is not None else options.get("key", options.get("variableKey"))
            if throw_for and options.get("type") == throw_for["type"] and key == throw_for["key"]:
                raise RuntimeError("module failed")
            following = options
            if "context" in before:
                following = {**following, "context": {**following["context"], **before["context"]}}
            redirect = feature_key is not None and before.get("featureKey", {}).get(feature_key)
            if redirect:
                following = {**following, "featureKey": redirect}
            return following

        module["beforeEvaluation"] = before_evaluation
    after = spec.get("afterEvaluation")
    if after is not None:
        def after_evaluation(evaluation: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
            throw_for = after.get("throwFor")
            if throw_for and evaluation.get("type") == throw_for["type"] and evaluation.get("key") == throw_for["key"]:
                raise RuntimeError("module failed")
            if "set" in after and evaluation.get("type") == after.get("type"):
                return {**evaluation, **after["set"]}
            return evaluation

        module["afterEvaluation"] = after_evaluation
    if spec.get("bucketKey", {}).get("throws"):
        def bucket_key(options: dict[str, Any]) -> str:
            raise RuntimeError("bucketKey failed")

        module["bucketKey"] = bucket_key
    if spec.get("observeEvaluation", {}).get("throws"):
        def throws(evaluation: dict[str, Any], options: dict[str, Any]) -> None:
            raise RuntimeError("observer failed")

        module["observeEvaluation"] = throws
    return module


def typed(value: Any) -> str:
    """A value as JSON writes it, keys sorted, so True, 1 and 1.0 stay apart, as Python's == would not keep them."""
    return json.dumps(value, sort_keys=True)


def value_of(evaluation: dict[str, Any]) -> Any:
    """An observation's value: enabled for a flag, the variation's value, the variable's value or a package's details."""
    kind = evaluation.get("type")
    if kind == "flag":
        return evaluation.get("enabled", MISSING)
    if kind == "variation":
        if evaluation.get("variationValue") is not None:
            return evaluation["variationValue"]
        variation = evaluation.get("variation")
        return variation.get("value", MISSING) if isinstance(variation, dict) else MISSING
    if kind == "variable":
        return evaluation.get("variableValue", MISSING)
    return evaluation.get("details", MISSING)


def observed(evaluation: dict[str, Any], source: str, context: dict[str, Any], keys: list[str] | None) -> dict[str, Any]:
    record = {"type": evaluation.get("type"), "key": evaluation.get("key"), "source": source, "reason": evaluation.get("reason")}
    value = value_of(evaluation)
    if value is not MISSING:
        record["value"] = value
    # Only when the case asks for context, so an absent observeContext stays absent.
    if keys is not None:
        record["context"] = {key: context[key] for key in keys if key in context}
    return record


class ObservationsConformanceTests(unittest.TestCase):
    """Runs conformance/sdk-observations.json: what an observer sees of every evaluation, in order."""

    def test_fixture_version(self) -> None:
        self.assertEqual(FIXTURE["kind"], "featurevisor.sdk-observations")
        self.assertEqual(FIXTURE["schemaVersion"], 1)
        self.assertTrue(FIXTURE["cases"])

    def test_refuses_a_module_part_it_cannot_build(self) -> None:
        with self.assertRaises(ValueError):
            refuse_unknown({"afterEvaluation": {"type": "flag", "set": {}, "unknown": 1}})
        with self.assertRaises(ValueError):
            refuse_unknown({"bucketValue": {}})
        with self.assertRaises(ValueError):
            refuse_unknown({"bucketKey": {"returns": "x"}})

    def test_tells_true_from_one_and_one_from_one_point_zero(self) -> None:
        self.assertNotEqual(typed(True), typed(1))
        self.assertNotEqual(typed(1), typed(1.0))
        self.assertNotEqual(typed({"value": [1]}), typed({"value": [True]}))
        self.assertEqual(typed({"b": 1, "a": (2,)}), typed({"a": [2], "b": 1}))

    def test_every_case(self) -> None:
        # A fixture of another kind or version is refused before any case runs.
        if FIXTURE["kind"] != "featurevisor.sdk-observations" or FIXTURE["schemaVersion"] != 1:
            self.fail(f"Unsupported fixture {FIXTURE['kind']} {FIXTURE['schemaVersion']}")
        for case in FIXTURE["cases"]:
            with self.subTest(case=case["name"]):
                self.check(case)

    def check(self, case: dict[str, Any]) -> None:
        specs = case.get("modules", [])
        # Every module is read before any is added.
        for spec in specs:
            refuse_unknown(spec)
        modules = [module_of(spec, index) for index, spec in enumerate(specs)]
        observations: list[dict[str, Any]] = []
        after_evaluation: list[dict[str, Any]] = []
        diagnostics: list[str] = []
        f = create_featurevisor({
            "datafile": FIXTURE["datafile"], "context": FIXTURE["context"], "logLevel": "error",
            "onDiagnostic": lambda diagnostic: diagnostic["level"] == "error" and diagnostics.append(diagnostic["code"]),
        })
        for module in modules:
            self.assertIsNotNone(f.add_module(module))

        def record_after(evaluation: dict[str, Any], options: dict[str, Any]) -> dict[str, Any]:
            after_evaluation.append({"type": evaluation.get("type"), "key": evaluation.get("key")})
            return evaluation

        keys = case.get("observeContext")
        f.add_module({
            "name": "recorder",
            "afterEvaluation": record_after,
            "observeEvaluation": lambda evaluation, options: observations.append(
                observed(evaluation, options["source"], options["context"], keys)),
        })
        api: dict[str, Any] = {}
        f.add_module({"name": "package", "setup": api.update})

        for index, call in enumerate(case["calls"]):
            method = call["method"]
            if method == "setDatafile":
                f.set_datafile({**FIXTURE["datafile"], "revision": call["revision"]}, True)
                continue
            if method in ("evaluate", "read"):
                value = self.package_call(api, method, call["entry"])
            else:
                target = f.spawn(call["child"]) if "child" in call else f
                args = list(call.get("args", []))
                # A getter's options come after its keys and its context, an empty one when args give none.
                if "options" in call:
                    names = [arg for arg in args if isinstance(arg, str)]
                    context = next((arg for arg in args if isinstance(arg, dict)), {})
                    args = [*names, context, call["options"]]
                value = getattr(target, method)(*args)
            if "value" in call:
                self.assertEqual(typed(value), typed(call["value"]), f"call {index} {method}")
        self.assertEqual([typed(item) for item in observations], [typed(item) for item in case["observations"]])
        if "afterEvaluation" in case:
            self.assertEqual(after_evaluation, case["afterEvaluation"])
        self.assertEqual(diagnostics, case.get("diagnostics", []))
        f.close()

    @staticmethod
    def package_call(api: dict[str, Any], method: str, entry: dict[str, Any]) -> Any:
        request = {"type": entry["type"], "key": entry["key"]}
        if method == "read":
            return api["read"](request, lambda scope: scope.match_conditions(entry["conditions"]))

        def answer(scope: Any) -> dict[str, Any]:
            matched: Any = MISSING
            if entry.get("catch"):
                try:
                    matched = scope.match_conditions(entry["conditions"])
                except Exception:  # noqa: BLE001
                    pass  # The callback catches, and still cannot answer in part.
                try:
                    if "then" in entry:
                        scope.match_conditions(entry["then"])
                except Exception:  # noqa: BLE001
                    pass  # Every condition after a failure fails too.
            else:
                matched = scope.match_conditions(entry["conditions"])
            details: dict[str, Any] = {} if matched is MISSING else {"matched": matched}
            if "region" in scope.context:
                details["region"] = scope.context["region"]
            return {"reason": "answered", "details": details}

        evaluation = api["evaluate"](request, answer)
        value = {"type": evaluation["type"], "key": evaluation["key"], "reason": evaluation["reason"]}
        if evaluation["reason"] != "error" and "details" in evaluation:
            value["details"] = evaluation["details"]
        return value


if __name__ == "__main__":
    unittest.main()
