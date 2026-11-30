import json
import unittest
from pathlib import Path

from featurevisor import create_featurevisor
from featurevisor.schemas import create_schemas
from featurevisor.schemas._json import stringify

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "conformance" / "schemas-validation.json").read_text())
BUILT = json.loads((ROOT / "conformance" / "schemas-datafile.json").read_text())


def canonical(value):
    """JSON text with keys sorted and numbers by value, so values compare by what they mean."""
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(key) + ":" + canonical(value[key]) for key in sorted(value)) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical(item) for item in value) + "]"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return repr(float(value))
    return stringify(value)


def portable(issue):
    fields = {"code": issue.code, "path": list(issue.path), "params": dict(issue.params)}
    if issue.mutation is not None:
        fields["mutation"] = issue.mutation
    return canonical(fields)


class SchemasValidationConformanceTests(unittest.TestCase):
    """Runs conformance/schemas-validation.json, the cases every schemas package passes."""

    def test_fixture_version(self) -> None:
        self.assertEqual(FIXTURE["kind"], "featurevisor.schemas-validation")
        self.assertEqual(FIXTURE["schemaVersion"], 2)
        self.assertTrue(FIXTURE["cases"])

    def test_every_case(self) -> None:
        for case in FIXTURE["cases"]:
            with self.subTest(case=case["name"]):
                diagnostics: list[str] = []
                f = create_featurevisor({
                    "datafile": {"schemaVersion": "4", "revision": "1", "segments": case.get("segments", {}),
                                 "features": {}, "variables": {}, "schemas": case["schemas"]},
                    # Errors reach onDiagnostic only at their own level or below.
                    "context": case.get("context", {}), "logLevel": "error",
                    "onDiagnostic": lambda diagnostic: diagnostics.append(diagnostic["code"]),
                })
                s = create_schemas(f)
                expected = sorted(canonical({key: issue[key] for key in ("code", "path", "params", "mutation") if key in issue})
                                  for issue in case["issues"])
                # Twice, so a compiled schema answers as a fresh one does.
                for _ in range(2):
                    actual = sorted(portable(issue) for issue in s.validate(case["schema"], case["value"]).issues)
                    self.assertEqual(actual, expected)
                # The error diagnostics the case reports, each once, when it gives them.
                if "diagnostics" in case:
                    self.assertEqual(sorted(diagnostics), sorted(case["diagnostics"]))


class BuiltDatafileTests(unittest.TestCase):
    """conformance/schemas-datafile.json: a datafile the CLI built, with conditions as JSON
    text, against what the JavaScript package answers for it, messages and handle members
    included."""

    datafile = BUILT["datafile"]
    expected = BUILT

    def test_fixture_version(self) -> None:
        self.assertEqual(BUILT["kind"], "featurevisor.schemas-datafile")
        self.assertEqual(BUILT["schemaVersion"], 1)

    def schemas(self, context=None):
        return create_schemas(create_featurevisor({"datafile": self.datafile, "context": context or {}, "logLevel": "fatal"}))

    def test_validates_as_javascript_does(self) -> None:
        for case in self.expected["cases"]:
            with self.subTest(schema=case["schema"], value=case["value"]):
                result = self.schemas(case["context"]).validate(case["schema"], case["value"])
                actual = sorted(canonical({"message": issue.message, "path": list(issue.path), "code": issue.code,
                                           "params": dict(issue.params), "schema": issue.schema,
                                           **({"mutation": issue.mutation} if issue.mutation else {})})
                                for issue in result.issues)
                self.assertEqual(actual, sorted(canonical(issue) for issue in case["issues"]))

    def test_describes_fields_as_javascript_does(self) -> None:
        s = self.schemas()
        sign_up = s.get("signUp")
        business = sign_up.with_input({"accountType": "business"})
        handles = {
            "signUp": sign_up, "accountType": sign_up.field("accountType"), "displayName": sign_up.field("displayName"),
            "taxId": sign_up.field("taxId"), "businessTaxId": business.field("taxId"), "business": business,
            "newsletter": sign_up.field("newsletter"), "businessNewsletter": business.field("newsletter"),
            "checkout": s.get("checkout"), "register": s.get("register"), "profile": s.get("profile"),
        }

        def constraints(value):
            names = (("required", value.required or None), ("minLength", value.min_length), ("maxLength", value.max_length),
                     ("min", value.min), ("max", value.max), ("step", value.step), ("multiple", value.multiple or None))
            return {name: item for name, item in names if item is not None}

        for name, handle in handles.items():
            with self.subTest(handle=name):
                wanted = self.expected["members"][name]
                self.assertEqual(handle.path, wanted["path"])
                self.assertEqual([field.name for field in handle.fields], wanted["fieldKeys"])
                self.assertEqual(handle.render_as, wanted["renderAs"])
                self.assertEqual(handle.reads, wanted["reads"])
                self.assertEqual(canonical(handle.annotations), canonical(wanted["annotations"]))
                if handle.render_as == "object":
                    actual_constraints = {key: constraints(value) for key, value in handle.field_constraints.items()}
                    actual_options = {key: [dict(option.fields) for option in options] for key, options in handle.field_options.items()}
                else:
                    actual_constraints = constraints(handle.constraints)
                    actual_options = [dict(option.fields) for option in handle.options]
                self.assertEqual(canonical(actual_constraints), canonical(wanted["constraints"]))
                self.assertEqual(canonical(actual_options), canonical(wanted["options"]))


if __name__ == "__main__":
    unittest.main()
