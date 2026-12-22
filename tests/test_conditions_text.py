import json
import unittest

from featurevisor import create_featurevisor
from featurevisor.conditions import is_conditions_text

CONDITIONS = json.dumps([{"attribute": "country", "operator": "equals", "value": "nl"}])


class ConditionsTextTests(unittest.TestCase):
    """Text is conditions when it starts with an object, a list or a string, white space as JavaScript reads it apart."""

    def test_which_text_is_conditions(self) -> None:
        for lead in ("", " ", "\n\t", " ", "﻿", " ", " ", "　"):
            self.assertTrue(is_conditions_text(f"{lead}[]"), repr(lead))
        # U+0085 and U+001C are white space to Python and not to JavaScript, so such text is a segment key.
        for lead in ("\u0085", "\u001c", "x"):
            self.assertFalse(is_conditions_text(f"{lead}[]"), repr(lead))

    def test_a_package_matches_conditions_after_white_space_json_allows_and_reports_the_rest(self) -> None:
        diagnostics: list[str] = []
        f = create_featurevisor({"datafile": {"schemaVersion": "4", "revision": "1", "segments": {}, "features": {}},
                                 "context": {"country": "nl"}, "logLevel": "error",
                                 "onDiagnostic": lambda diagnostic: diagnostics.append(diagnostic["code"])})
        api: dict = {}
        f.add_module({"name": "package", "setup": api.update})

        def match(text: str) -> bool:
            return api["read"]({"type": "schema", "key": "a"}, lambda scope: scope.match_conditions(text))

        self.assertTrue(match(f"\n  {CONDITIONS}"))
        self.assertEqual(diagnostics, [])
        # JavaScript reads these as conditions, and JSON refuses the white space, which is not its own.
        self.assertFalse(match(f" {CONDITIONS}"))
        self.assertFalse(match(f"﻿{CONDITIONS}"))
        self.assertEqual(diagnostics, ["conditions_parse_error", "conditions_parse_error"])
        diagnostics.clear()
        # And this is a segment key, which no segment answers.
        self.assertFalse(match(f"\u0085{CONDITIONS}"))
        self.assertNotIn("conditions_parse_error", diagnostics)
        f.close()


if __name__ == "__main__":
    unittest.main()
