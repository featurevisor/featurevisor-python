import json
import unittest
from pathlib import Path
from typing import Any

from featurevisor import create_featurevisor
from featurevisor.schemas import create_schemas

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "conformance" / "schemas-evaluations.json").read_text())

# The module behaviours this runner can build, by phase.
KNOWN = {"afterEvaluation": {"type", "set"}}


def refuse_unknown(spec: dict[str, Any]) -> None:
    for phase, parts in spec.items():
        if phase not in KNOWN:
            raise ValueError(f"Unknown module phase {phase}")
        for part in parts:
            if part not in KNOWN[phase]:
                raise ValueError(f"Unknown {phase} part {part}")


def as_json(value: Any) -> Any:
    """A value as JSON holds it, so a tuple reads as the list it is written as."""
    return json.loads(json.dumps(value))


def issues_of(issues: list[dict[str, Any]], expected: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Issues by path and code, with their mutation where the expected issues name one, in a stable order,
    for the details an observer sees, which list each issue whole."""
    named = any("mutation" in issue for issue in expected)
    picked = []
    for issue in issues:
        item = {"path": list(issue["path"]), "code": issue["code"]}
        if named and issue.get("mutation") is not None:
            item["mutation"] = issue["mutation"]
        picked.append(item)
    return sorted(picked, key=lambda item: json.dumps(item, sort_keys=True))


def unmatched(actual: list[dict[str, Any]], expected: list[dict[str, Any]]) -> list[Any]:
    """What fails to pair the result's issues with the expected ones, in any order: each expected issue
    takes one actual issue of its path and code, and of its mutation only when it names one."""
    left = [{"path": list(issue["path"]), "code": issue["code"], "mutation": issue.get("mutation")} for issue in actual]
    missing = []
    for issue in expected:
        for index, candidate in enumerate(left):
            if (candidate["path"] == list(issue["path"]) and candidate["code"] == issue["code"]
                    and ("mutation" not in issue or candidate["mutation"] == issue["mutation"])):
                del left[index]
                break
        else:
            missing.append(issue)
    return missing + left


def sorted_details(observation: dict[str, Any]) -> dict[str, Any]:
    """An observation with a schema's issues in a stable order, since engines list them in their own."""
    value = observation.get("value")
    if observation["type"] != "schema" or not isinstance(value, dict) or "issues" not in value:
        return observation
    return {**observation, "value": {**value, "issues": issues_of(value["issues"], value["issues"])}}


class SchemasEvaluationsConformanceTests(unittest.TestCase):
    """Runs conformance/schemas-evaluations.json: what a schema validation tells the modules that observe it."""

    def test_fixture_version(self) -> None:
        self.assertEqual(FIXTURE["kind"], "featurevisor.schemas-evaluations")
        self.assertEqual(FIXTURE["schemaVersion"], 1)
        self.assertTrue(FIXTURE["cases"])

    def test_compares_a_mutation_only_where_the_expected_issue_names_one(self) -> None:
        actual = [{"path": ("a",), "code": "required", "mutation": "m"}, {"path": ("b",), "code": "required", "mutation": "n"}]
        self.assertEqual(unmatched(actual, [{"path": ["a"], "code": "required", "mutation": "m"},
                                            {"path": ["b"], "code": "required"}]), [])
        self.assertNotEqual(unmatched(actual, [{"path": ["a"], "code": "required", "mutation": "other"},
                                               {"path": ["b"], "code": "required"}]), [])
        self.assertNotEqual(unmatched(actual, [{"path": ["a"], "code": "required"}]), [])

    def test_every_case(self) -> None:
        # A fixture of another kind or version is refused before any case runs.
        if FIXTURE["kind"] != "featurevisor.schemas-evaluations" or FIXTURE["schemaVersion"] != 1:
            self.fail(f"Unsupported fixture {FIXTURE['kind']} {FIXTURE['schemaVersion']}")
        for case in FIXTURE["cases"]:
            with self.subTest(case=case["name"]):
                self.check(case)

    def check(self, case: dict[str, Any]) -> None:
        specs = case.get("modules", [])
        for spec in specs:
            refuse_unknown(spec)
        observations: list[dict[str, Any]] = []
        diagnostics: list[str] = []
        f = create_featurevisor({
            "datafile": FIXTURE["datafile"], "context": FIXTURE["context"], "logLevel": "warn",
            "onDiagnostic": lambda diagnostic: diagnostics.append(diagnostic["code"]),
        })
        for index, spec in enumerate(specs):
            after = spec["afterEvaluation"]
            f.add_module({
                "name": f"case-module-{index}",
                "afterEvaluation": lambda evaluation, options, after=after: (
                    {**evaluation, **after["set"]} if evaluation.get("type") == after["type"] else evaluation),
            })

        def record(evaluation: dict[str, Any], options: dict[str, Any]) -> None:
            observation = {"type": evaluation["type"], "key": evaluation.get("key"), "source": options["source"],
                           "reason": evaluation["reason"]}
            value = evaluation.get("enabled") if evaluation["type"] == "flag" else evaluation.get("details")
            if value is not None:
                observation["value"] = as_json(value)
            observations.append(observation)

        f.add_module({"name": "recorder", "observeEvaluation": record})
        result = create_schemas(f).get(case["schema"]).validate(case["value"])
        issues = [{"path": issue.path, "code": issue.code, "mutation": issue.mutation} for issue in result.issues]

        self.assertEqual(unmatched(issues, case["issues"]), [])
        # As JSON writes them, keys sorted, so True, 1 and 1.0 stay apart.
        self.assertEqual([json.dumps(sorted_details(item), sort_keys=True) for item in observations],
                         [json.dumps(sorted_details(item), sort_keys=True) for item in case["observations"]])
        self.assertEqual(sorted(diagnostics), sorted(case["diagnostics"]))
        f.close()


if __name__ == "__main__":
    unittest.main()
