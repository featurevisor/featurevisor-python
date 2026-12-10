# Release notes

## 4.3.0

- Every evaluation has a `key`, and a package's evaluation has its own `type` and `details`.
- A module can have `observeEvaluation`, which sees every evaluation the caller gets, errors included, with where it came from and its context. One that raises is reported as `module_observer_error`.
- `afterEvaluation` runs for a package's evaluations too, such as a schema validation, so a module that changes every evaluation without checking `type` changes those too.
- The module API's `evaluate` now answers through every phase, with a callback answering `{"reason": ..., "details": ...}`. What it did before is `read`, so a package built on the earlier `evaluate` answers `error` until it moves to `read`. The schemas subpackage moves with the SDK.
- An `afterEvaluation` that returns anything but a dictionary, `None` included, fails the evaluation.
- Merges into the context and sticky values from several threads at once lose no update, and subscribing to diagnostics from several threads loses no subscription.
- A module's name is held while its `setup` runs, so a module of that name added meanwhile, by that `setup`, a diagnostic handler or another thread, is refused as `duplicate_module` before its own `setup`. Before, a module its `setup` added was registered beside it under the same name.
- When a module's `beforeEvaluation` raises, none of the phase's changes apply, and the failed evaluation is named as asked. A failed evaluation is otherwise named as a successful one would be, after the feature a module redirected to.
- A dependency read twice in one evaluation is evaluated, and so seen by modules, once, when the context holds `NaN`, infinities, times, `UUID`, `Enum`, `Decimal` or `timedelta` values, or read only mappings, tuples, sets and other collections, which turned the memo off before. A context of more than 10,000 values is not memoized at all, so a very large one costs a length check rather than a walk on every dependency read.
- An evaluation that fails while evaluating, as when a `bucketKey` hook raises, never reaches `afterEvaluation`, and a variation or variable whose flag failed so reports one `evaluation_error`, not two.
- A `beforeEvaluation` that returns anything but a dictionary fails the evaluation, a global variable's included, with an error naming the module, which raised before.
- A module whose `beforeEvaluation` builds options of its own, without the datafile and diagnostics it was given, no longer fails getters and package conditions: the evaluation reads the instance's own.
- An `afterEvaluation` that returns a new evaluation without a `key` keeps the evaluation's key.
- `get_feature_evaluations` and `get_variable_evaluations` mark every read as `bulk`, so a module that starts observing during one sees the rest as `bulk` rather than `application`.
- A composition member that is not an object fails the variable that composes it, and what asked for that, with one `evaluation_error`, where it read as `None` before.
- A diagnostic handler or event listener that raises an error whose text cannot be read, or a console that cannot be written to, fails no evaluation and stops no observer.
- A reason a module answers as text shows as that text in a global variable's debug diagnostic and in OpenFeature's `featurevisorReason`, and a module that leaves the reason out fails neither, where a global variable read with debug diagnostics on failed.
- A schema validation whose condition fails, such as one reading a dependency cycle, fails the value closed with a `refineError`, where that condition only failed itself before.
- A failure inside a package's `read` or `match_conditions` is reported as `evaluation_error` from the instance, with no module name, to every diagnostic handler, the module that asked's own included. It was reported as that module's own, and skipped its handlers.
- A failed variation or variable returns the call's default whatever failed, a module's `beforeEvaluation` or `afterEvaluation`, the evaluation or its dependencies, a global variable's included, and the detailed evaluation carries it with reason `error`. Before, only a failure while evaluating returned the default, and the others returned `None`.

## 4.2.0

- Conditions written for a newer release than the SDK, such as an operator, a key or a `valueFrom` source it does not know, fail closed and report `condition_unsupported`, in definitions and in a package's conditions alike.
- A comparison can read its other side through `valueFrom`, from the context, a global variable or a feature's variable, and in a package's conditions from its readers.
- A variable comparison through a path holding a part that is neither text nor an index, such as a negative number, a fraction, a number past 2^53, `NaN`, infinity, `True`, `None` or an object, failed the evaluation with reason `error`. It now reads nothing, so the comparison does not match and `not` around it matches. A path given as text rather than compiled, and a part naming `__proto__`, `prototype` or `constructor`, still fail the evaluation.
- Any other comparison lint refuses, which Core never writes, does not match and never fails the evaluation.
