import subprocess
import unittest
from unittest import mock

from featurevisor.project import FeaturevisorProject

EMPTY = '{"kind":"featurevisor.test-execution","schemaVersion":1,"tests":[]}'
REJECTED = '{"error":{"code":"invalid_cli_arguments","message":"Unknown arguments: with-schemas, withSchemas","details":{}}}'


class SchemaSpecsListingTests(unittest.TestCase):
    def setUp(self) -> None:
        FeaturevisorProject.lists_schema_specs = True

    def tearDown(self) -> None:
        FeaturevisorProject.lists_schema_specs = True

    def test_asks_again_without_schema_specs_when_the_node_cli_predates_them(self) -> None:
        listings = []

        def run(project, *args, check=True, include_set=True):
            listings.append(args)
            if "--with-schemas" in args:
                return subprocess.CompletedProcess(args, 1, stdout=REJECTED, stderr="")
            return subprocess.CompletedProcess(args, 0, stdout=EMPTY, stderr="")

        with mock.patch.object(FeaturevisorProject, "run", run):
            for _ in range(2):
                self.assertEqual(FeaturevisorProject("project").list_tests(), [])
        # Asked with the option once, then without it for the rest of the run.
        self.assertEqual(["--with-schemas" in args for args in listings], [True, False, False])
