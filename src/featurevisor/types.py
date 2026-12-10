from __future__ import annotations

import sys
from typing import Any, Callable, Literal, TypeAlias, TypedDict

if sys.version_info >= (3, 11):
    from typing import NotRequired
else:
    from typing_extensions import NotRequired

AttributeValue = Any
VariableValue = Any
VariationValue = Any
Context = dict[str, AttributeValue]
FeatureKey = str
VariableKey = str
SegmentKey = str
RuleKey = str
BucketKey = str
BucketValue = int

LogLevel = Literal["fatal", "error", "warn", "info", "debug"]
EventName = Literal[
    "datafile_set", "context_set", "sticky_features_set",
    "sticky_variables_set", "error"
]


class EvaluatedFeature(TypedDict, total=False):
    enabled: bool
    variation: VariationValue
    variables: dict[VariableKey, VariableValue]


StickyFeatures = dict[FeatureKey, EvaluatedFeature]
StickyVariables = dict[VariableKey, VariableValue]
EvaluatedFeatures = dict[FeatureKey, EvaluatedFeature]
EvaluatedVariables = dict[VariableKey, VariableValue]


class RequiredFeature(TypedDict, total=False):
    feature: FeatureKey
    enabled: bool
    variation: VariationValue


RequiredFeatureExpression: TypeAlias = str | RequiredFeature | dict[str, list["RequiredFeatureExpression"]]
RequiredFeatures: TypeAlias = RequiredFeatureExpression | list[RequiredFeatureExpression]


class VariableOverride(TypedDict, total=False):
    key: str
    keyPath: list[str]
    conditions: Any
    segments: Any
    requiredFeatures: RequiredFeatures
    operations: list[dict[str, Any]]
    onMatch: int
    onMiss: int
    value: VariableValue


class Variation(TypedDict, total=False):
    value: VariationValue
    weight: int
    variables: dict[VariableKey, VariableValue]
    variableOverrides: dict[VariableKey, list[VariableOverride]]


class VariableSchema(TypedDict, total=False):
    type: str
    defaultValue: VariableValue
    disabledValue: VariableValue
    useDefaultWhenDisabled: bool
    deprecated: bool


class GlobalVariable(VariableSchema, total=False):
    conditions: Any
    compose: str | list[dict[str, Any]]
    key: VariableKey
    hash: str
    requiredFeatures: RequiredFeatures
    overrides: list[VariableOverride]
    overrideProgram: list[VariableOverride]


class Allocation(TypedDict):
    variation: VariationValue
    range: list[int]


class Traffic(TypedDict, total=False):
    conditions: Any
    key: RuleKey
    segments: Any
    percentage: int
    enabled: bool
    variation: VariationValue
    variables: dict[VariableKey, VariableValue]
    variationWeights: dict[str, int]
    variableOverrides: dict[VariableKey, list[VariableOverride]]
    allocation: list[Allocation]


class Force(TypedDict, total=False):
    conditions: Any
    segments: Any
    enabled: bool
    variation: VariationValue
    variables: dict[VariableKey, VariableValue]


class Feature(TypedDict, total=False):
    conditions: Any
    key: FeatureKey
    hash: str
    deprecated: bool
    requiredFeatures: RequiredFeatures
    variablesSchema: dict[VariableKey, VariableSchema]
    disabledVariationValue: VariationValue
    variations: list[Variation]
    bucketBy: str | list[str] | dict[str, list[str]]
    traffic: list[Traffic]
    force: list[Force]


class Segment(TypedDict, total=False):
    archived: bool
    description: str
    conditions: Any


class DatafileContent(TypedDict):
    schemaVersion: str
    revision: str
    featurevisorVersion: NotRequired[str]
    segments: dict[SegmentKey, Segment]
    features: dict[FeatureKey, Feature]
    variables: NotRequired[dict[VariableKey, GlobalVariable]]


class Evaluation(TypedDict, total=False):
    """A flag's, a variation's, a variable's or a package's evaluation. type is "flag",
    "variation", "variable" or a package's own, such as "schema", whose evaluation has
    only type, key, reason, error and details. Check type before reading the rest."""

    type: str
    key: str
    """The datafile entry read: the feature's key for flags, variations and a feature's
    variables, the feature a module redirected to included, a global variable's own key,
    or a package's entry key."""
    featureKey: FeatureKey
    reason: str
    conditions: Any
    bucketKey: BucketKey
    bucketValue: BucketValue
    ruleKey: RuleKey
    error: Exception
    enabled: bool
    traffic: Traffic
    forceIndex: int
    force: Force
    stickyFeature: EvaluatedFeature
    variation: Variation
    variationValue: VariationValue
    variableKey: VariableKey
    variableValue: VariableValue
    variableSchema: VariableSchema
    variable: GlobalVariable
    variableOverrideIndex: int
    variableOverrideKey: str
    variableOverridePath: list[str]
    variableOverridePaths: list[list[str]]
    details: Any
    """A package's own answer, such as a schema validation's."""


class PackageAnswer(TypedDict, total=False):
    """What a package's callback answers for the module API's evaluate."""

    reason: str
    details: Any


class ObserveEvaluationOptions(TypedDict):
    """What observeEvaluation gets beside the evaluation."""

    source: Literal["application", "dependency", "bulk"]
    """application when the application asked, through a getter, a child's or a package's
    method, dependency when another evaluation asked for it, and bulk for the reads
    get_feature_evaluations and get_variable_evaluations make themselves."""
    context: Context
    """The context after every module's beforeEvaluation."""


class FeaturevisorDiagnostic(TypedDict, total=False):
    level: LogLevel
    code: str
    message: str
    module: str
    moduleName: str
    originalError: Exception
    details: dict[str, Any]


class FeaturevisorModule(TypedDict, total=False):
    name: str
    bucketKey: Callable[[dict[str, Any]], BucketKey]
    bucketValue: Callable[[dict[str, Any]], BucketValue]
    beforeEvaluation: Callable[[dict[str, Any]], dict[str, Any]]
    afterEvaluation: Callable[[Evaluation, dict[str, Any]], Evaluation]
    observeEvaluation: Callable[[Evaluation, ObserveEvaluationOptions], None]
    setup: Callable[[dict[str, Any]], None]
    close: Callable[[], None]


class TestResultAssertionError(TypedDict, total=False):
    type: str
    expected: Any
    actual: Any
    message: str
    details: dict[str, Any]


class TestResultAssertion(TypedDict, total=False):
    description: str
    duration: int
    passed: bool
    errors: list[TestResultAssertionError]


class TestResult(TypedDict, total=False):
    type: str
    key: str
    notFound: bool
    passed: bool
    duration: int
    assertions: list[TestResultAssertion]


class CLIOptions(TypedDict, total=False):
    projectDirectoryPath: str
    environment: str
    feature: str
    variable: str
    context: str
    keyPattern: str
    assertionPattern: str
    onlyFailures: bool
    quiet: bool
    verbose: bool
    showDatafile: bool
    variation: bool
    n: int
    inflate: int
    with_scopes: bool
    with_tags: bool
    schema_version: str
    populateUuid: list[str]


class ProjectConfig(TypedDict, total=False):
    environments: list[str] | bool
    datafilesDirectoryPath: str
    datafileNamePattern: str
    testsDirectoryPath: str
    featuresDirectoryPath: str
    segmentsDirectoryPath: str
