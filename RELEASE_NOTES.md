# Release notes

## 4.4.0

Changes for anyone upgrading, in the SDK and in the schemas subpackage.

Upgrading:

- Breaking, in the experimental schemas package only: its public names are JavaScript's. `SchemaValidationError` is `SchemaError`, `ValidationResult` is `SchemaResult`, `Constraints` is `FieldConstraints` and `Progress` is `SchemaProgress`. `flatten()` on a result and on the error is the `flattened` property. The `KINDS` and `RENDER_AS` tuples are gone, and `RenderAs` holds the kinds. The main SDK is unchanged.
- A release before 4.4.0 does not read `blank`, so it accepts an empty text for a required field that this one refuses. `engines` on a target does not stop this, so upgrade the applications that validate the same schema together.
- A validation's `value`, and what `parse` returns, is now the value as the rules read it, where it was always the value you gave. A value they read as it is comes back as it was given, a dataclass or a pydantic model included. One they change, by leaving out an excluded or blank field, trimming text or dropping the fields of a variant that was not chosen, comes back as the dictionaries and lists the package works with. A value you gave never changes. A result that failed still holds the value you gave.
- A value is read once before any rule sees it, so a field that is `excluded` is not there and never required, a field that says `blank: absent` is not there when it is `None`, `NaN`, empty or all white space, and text that says `trim: true` has none around it. White space is the set JavaScript trims, which differs from Python's at U+0085 and U+FEFF. Rules, conditions, lookups, checks in code and option sources all see what was read, and a check's `info.input` is read the same way.
- A schema node with a keyword or a `format` this release does not read now fails every value closed with a `refineError` issue and one `schema_keyword_unsupported` diagnostic, where it was ignored before. `format` reads `date`, `date-time` and `semver`, and any other name, such as `email`, is a project's own `pattern`.
- Mutations that reach nothing fail the value closed. A known operation whose path reaches nothing, such as a `set` under a field that is not there, an `append` to what is not a list or a `remove` past a list's end, fails the node with `refineError` and one `schema_mutation_error`, while a `set` may still add a key to an object or an item at a list's end. Operations apply in order, each against the rules as the earlier ones left them. Mutations or issue entries whose conditions hold a construct the SDK cannot read fail the node closed with `refineError` and `schema_keyword_unsupported` under `keyword` `conditions`.
- A `title` that is empty or all white space is no title. An issue about a field with a real `title` is worded in the form's words, such as `Display name must be at least 2 characters long.`, where it named the path and what it found. An untitled field keeps its message. A message function that answers no text passes to the next message.
- A `FieldConstraints` of an `integer` has `step` of its `multipleOf`, or 1, and `min` and `max` follow exclusive limits and the multiple, where `step` was always 1. A `number` has no `step`.
- `before` and `after` read a date alone, such as `2026-12-24`, on either side, as midnight UTC. A date alone did not match before, so a condition that relied on that now matches.
- Text is conditions when it starts with an object, a list or a string after JavaScript's white space, in a package's conditions, a feature, a segment and a segment test. Text that starts with U+0085 is a segment key now, and text that starts with U+FEFF or a no break space is conditions that fail to parse, where Python's own idea of white space decided it.
- `render_as` of a string with `format: date` is `"date"`.
- A package's evaluation details list an issue of an `issues` entry with the entry's key as `refine`, so two entries at one path are told apart.
- `progress` lists an object's fields in the order `required` lists them, then those `dependentRequired` brings, then what the fields hold by name, and a `required` issue brought by several keys names the first by name, in order of code points, as in every SDK.
- A field's handle from a view runs the `issues` entries of the objects around it, `with_input` on a field keeps the view's whole input, and a handle outside a view applies the mutations whose conditions read the context alone.
- Form data keeps every row posted, numbered from 0 in index order, reads an `integer` as a sign and digits and a `number` as a decimal, leaves out names with a `__proto__`, `prototype` or `constructor` step, takes `labels["member.joined"]` as one key and an empty item named by its index as an empty string, and `from_form_data(data, context)` reads again under the mutations it brings, at most ten times.
- Form data is read by the value: each row and each open value under the mutations its own value brings, a field several variants share by the variant the value chooses, an all empty row of nullable objects kept, an optional object nothing was posted for absent, an open object's keys as text, and only a box missing as `False`. An empty file posted by a form reads as an empty text, and reading starts with no input at the handle's own place and stops at the first reading seen before.
- A key a path would read otherwise is written quoted, `labels["member.joined"]`, everywhere a path is written, and an open object's value issue carries `key` in its params.
- An optional object nobody filled in is not there: reading leaves it out, `starting_values` never starts one from defaults alone, a field inside one has its object's fields among its dependents, and a field of a view whose object holds no value is not asked for.
- `progress` counts fields that take a value, never an object, and counts an empty list and a value that is no longer a choice as missing. `FieldConstraints` of a list hold `min_items` and `max_items`, an item without a title takes its list's, a key an open object requires is worded by its own key everywhere, and an `enum` issue of a list of consts names the mutation that changed a branch.
- A check answers `True`, `False` or `{"params": {...}}`, whose params join the issue's and fill its message. Checks on one place run in order and stop at the first that fails, lookups first. A check's issue on a field only a mutation adds has that field's title, and `reads` and `dependents` include what checks and option sources name in their `reads`.
- A lookup keyed by a field with no value waits with no issue and no diagnostic, unless `ifMissing` gives a value. A missing discriminator names only a mutation that writes the `oneOf` or a whole branch, a saved optional object that holds no value starts as nothing saved, `readOnly` on an object reaches its fields, and progress counts a choice a lookup took away as missing.
- `dependents` of a path also lists what reads around it and what reads inside it, bar the fields at or inside the path, a field's handle runs a check that reads only inside the field, and the fields of an object its parent always requires no longer list each other.
- `version` is the schema's hash and a digest of what its rules read outside the value in the handle's context, so a context change that none of them answers differently keeps it, and no attribute's value is in it.
- A refused spec fails each case with the refusals under its own assertion and the spec's own, and `expectedConstraints` and `expectedExcluded` reach fields by walking keys and indexes, never by joining with dots.
- A field path of more than 256 steps, longer than any form holds, is validated alone and has no `dependents`.

New:

- A package's evaluation reads values with `scope.read(source)`, the attribute, global variable or feature's variable a condition's `valueFrom` reads, in the same session and with the entry as what asked. It answers `featurevisor.conditions.MISSING` for a source with no value, and a read that fails fails the whole of `evaluate` and only itself in `read`.
- Schemas judge `oneOf` variants, objects told apart by one field, as one object for a value. The field is required, an unknown choice is an `enum` issue, and the fields of other variants are left out.
- A mutation's path can go on past a `schema` reference and changes that use of the schema alone.
- Limits, lengths, counts and an `enum` can be read from an attribute, a variable or a table, with `ifMissing` saying what to do without a value, and so can a field's `default` and an issues entry's `params`.
- New rules `exclusiveMinimum`, `exclusiveMaximum`, `multipleOf` and `dependentRequired`, with issue codes of the same names, and the format `date`.
- An issue names the mutation that asked for its rule, and a mutation that adds one key to `required` is never named for the others.
- A handle has `excluded`, `payload`, `progress`, `dependents`, `version`, `hash`, `starting_values` and `from_form_data`, to render a form, show what is left, validate again at the right time, start a form from a saved record and read what a browser posts, as pairs from `parse_qsl` or a mapping from `parse_qs`. `order_issues` puts issues in the order of the form.
- Issues, flattened issues, constraints, options and progress have `to_dict()` in the JavaScript shape, `formErrors` and `fieldErrors` included, for `json.dumps`. Attribute names stay in snake case.
- `flatten_issues` and `order_issues` are exported from `featurevisor.schemas` for any list of issues, and a `SchemaIssue` of your own needs only a message, a path and a code, since `params` and `schema` default to empty.
- `IssueCode` holds the issue codes as constants, and `RenderAs` the render kinds, which replaces the `KINDS` tuple. Values are the same strings.
- `SchemaIssue.of(path, code, message)` builds an issue of your own.
- A form's `messages` take the shape of a schema's `messages`: a key that holds a message is an issue code and a key that holds a map is a field path, so `"address.city"` written out and `{"address": {"city": ...}}` nested word the same field, and an item is `[]` at any index.
- `ais_valid` and `aparse` are the async twins of `is_valid` and `parse`, beside `avalidate`.
- `from_form_data` also reads a raw `application/x-www-form-urlencoded` body as text or bytes, decoded as `URLSearchParams` does, and the multi dict of Django, werkzeug and Starlette, and raises a `TypeError` that says what it takes for anything else.
- `SchemaResult.to_dict()` is Standard Schema's shape, `{"value": ...}` when it passes and `{"issues": [...]}` when it fails.
- `starting_values` takes its context by position as well as by keyword, as `validate` and `with_input` do.
- The module API gains an optional `find_unsupported_condition(conditions, options)`, also `findUnsupportedCondition`, which names the first construct in conditions the SDK does not know. It is an addition, and nothing else in the main SDK changes.
- Schema specs take `stickyFeatures`, `stickyVariables` and `expectedConstraints`.
- Schema specs can expect the fields a view leaves out with `expectedExcluded`, and a list's `minItems` and `maxItems` in `expectedConstraints`.
- Schema specs name why a datafile lacks the schema in three ways, as the JavaScript runner does: a target that builds schema 2 datafiles, a target that does not deliver the schema, and a datafile without a target whose file could not be read.
- The module API has `get_generation()`, which counts what evaluations read and grows with every new datafile, context, sticky value and module, before any listener hears of the change.

Fixed:

- A request cannot decide how long a validation takes. Checks in code beside many rows, a recursive `oneOf`, many combinations of mutations, many excluded or listed fields, long field paths, the dependents of a large group and a posted number of thousands of digits no longer cost far more than their size, and what a schema keeps per combination is bounded.
- A module or event listener added before `create_schemas` gets answers under the change of context, sticky values or datafile it hears of, where it could get the ones from before.
- A key the datafile lacks leaves nothing behind in what a schema works out per key, however many a request names.
- A view no longer keeps answers computed under an older context labelled with a newer one when `set_context` lands during a read, an issue's `options` and `const` params are copies that share nothing with the datafile, and a path that names a list index more than 1,024 past the end of the list places nothing and validates the field's value on its own.
- A datafile set with the same revision as the one before reaches every cache, diagnostics are told again for each datafile set, and a `oneOf` of constants through references is decided for the schemas it leads to at each call.
- `version` follows a datafile that keeps its revision, and `subscribe` follows `version`, a context change included. Checks run only for a field the rules have now, a check that reads its own field across rows has the other rows as dependents, check params must be JSON values, and `field` takes a whole number for a row.
- A reference that comes back to its schema at the same value fails closed at once with `refineError` and `schema_reference_depth`, so branches that each lead back cannot multiply. A listed `const` or `enum` value is checked against every `format`. A path's quotes in brackets lose one at each end, as in JavaScript. What a schema remembers of what a request names is bounded, at 1,024 entries.
- `starting_values` of a long list is linear, since a list whose rows nothing tells apart is described once.
- No schema or value runs Python out of stack: walks that take steps without going into the value are counted, a list is checked for repeats in one pass, and two values nested more than 1,024 levels deep are the same.
- `from_form_data` reads choices written as constants, such as `oneOf: [{const: 1}, {const: 2}]`, as the numbers or booleans they are, nullable or not, and a list that can be `null` by its name given several times. Both were read as text before, which the field's rules refused.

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
