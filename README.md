# Featurevisor Python SDK <!-- omit in toc -->

The Featurevisor Python SDK evaluates flags, variations and variables in Python applications, from a datafile it holds in memory. The package is `featurevisor`, for Python 3.10 and later.

## Table of contents <!-- omit in toc -->

- [Install](#install)
- [Create an instance](#create-an-instance)
  - [Concurrency](#concurrency)
- [Context](#context)
- [Check a flag](#check-a-flag)
- [Get a variation](#get-a-variation)
- [Get a variable](#get-a-variable)
  - [Typed methods](#typed-methods)
  - [Composed variables](#composed-variables)
- [Default values](#default-values)
- [Evaluate everything at once](#evaluate-everything-at-once)
  - [Hand results from server to client](#hand-results-from-server-to-client)
- [Sticky values](#sticky-values)
- [Update the datafile](#update-the-datafile)
  - [Merge or replace](#merge-or-replace)
  - [Refresh on an interval](#refresh-on-an-interval)
- [Child instances](#child-instances)
- [Events](#events)
  - [`datafile_set`](#datafile_set)
  - [`context_set`](#context_set)
  - [`sticky_features_set`](#sticky_features_set)
  - [`sticky_variables_set`](#sticky_variables_set)
  - [`error`](#error)
- [Diagnostics](#diagnostics)
  - [Evaluation errors](#evaluation-errors)
- [Evaluation details](#evaluation-details)
  - [Evaluation reasons](#evaluation-reasons)
- [Modules](#modules)
  - [Dependency evaluations](#dependency-evaluations)
  - [Register a module](#register-a-module)
  - [Read the datafile from a module](#read-the-datafile-from-a-module)
- [Schemas](#schemas)
  - [Create a schemas instance](#create-a-schemas-instance)
  - [Validate a value](#validate-a-value)
  - [Read the issues](#read-the-issues)
  - [Get a handle](#get-a-handle)
  - [Read constraints and choices](#read-constraints-and-choices)
  - [Read annotations](#read-annotations)
  - [Start a form](#start-a-form)
  - [Follow the values typed so far](#follow-the-values-typed-so-far)
  - [Leave out what does not apply](#leave-out-what-does-not-apply)
  - [Show what is left](#show-what-is-left)
  - [Validate again at the right time](#validate-again-at-the-right-time)
  - [Choose the messages](#choose-the-messages)
  - [Check in code](#check-in-code)
  - [Options from your application](#options-from-your-application)
  - [Read form data](#read-form-data)
  - [Validate on the server](#validate-on-the-server)
  - [Listen for changes](#listen-for-changes)
  - [Values in other shapes](#values-in-other-shapes)
  - [Patterns](#patterns)
  - [When validation fails closed](#when-validation-fails-closed)
- [Close](#close)
- [OpenFeature](#openfeature)
  - [Installation](#installation)
  - [Provider setup](#provider-setup)
  - [Flag key mapping](#flag-key-mapping)
  - [Context mapping](#context-mapping)
  - [Resolution details](#resolution-details)
  - [Tracking](#tracking)
  - [Using an existing Featurevisor instance](#using-an-existing-featurevisor-instance)
- [CLI usage](#cli-usage)
  - [Test](#test)
  - [Benchmark](#benchmark)
  - [Assess distribution](#assess-distribution)
- [GitHub repositories](#github-repositories)
- [Development](#development)
- [Releasing](#releasing)
- [License](#license)

<!-- FEATUREVISOR_DOCS_BEGIN -->

## Install

```bash
pip install "featurevisor>=4.0.0,<5"
```

The SDK supports Python 3.10 and later. Upgrading an existing application? Follow the [Python migration guide](https://featurevisor.com/docs/migrations/v4/python/).

## Create an instance

Fetch a [datafile](https://featurevisor.com/docs/building-datafiles/) and create an instance with it:

```python
from urllib.request import urlopen
import json

from featurevisor import create_featurevisor

datafile_url = "https://cdn.example.com/featurevisor-all.json"

with urlopen(datafile_url) as response:
    datafile_content = json.load(response)

f = create_featurevisor({
    "datafile": datafile_content,
})
try:
    print(f.is_enabled("checkout", {"userId": "user-4"}))
finally:
    f.close()
```

This example closes the instance at once. In a long running application, keep it for every evaluation and close it at shutdown. `datafile` takes parsed content or a JSON string. Every option is optional, so an instance can start without a datafile and [receive one later](#update-the-datafile):

| Option                              | Sets                             |
| ----------------------------------- | -------------------------------- |
| `datafile`                          | The datafile to evaluate         |
| `context`                           | The [instance context](#context) |
| `stickyFeatures`, `stickyVariables` | [Sticky values](#sticky-values)  |
| `logLevel`, `onDiagnostic`          | [Diagnostics](#diagnostics)      |
| `modules`                           | [Modules](#modules)              |

Create one instance and reuse it. On a server that handles many users, give each request a [child instance](#child-instances).

### Concurrency

Evaluations are safe from many threads once an instance is set up. A package evaluation's scope is the exception: its conditions answer in one dependency session, so use it only inside the callback it is passed to, one call at a time. Separate package evaluations are safe from many threads. `set_datafile`, `set_context`, `set_sticky_features`, `set_sticky_variables`, `add_module` and `remove_module` are safe from many threads, during evaluations too. Each replaces what it changes whole, under a lock, so merges from several threads lose no update, and an evaluation or an observer that holds a context keeps it as it was. An evaluation already running finishes on the definition it chose, while the dependencies it reads later use the datafile set meanwhile. Call `close` once nothing else uses the instance. Module, event and diagnostic callbacks synchronize any state of their own.

Every method also has a camelCase name, such as `isEnabled` and `getVariable`.

## Context

Context is a plain dictionary of [attribute](https://featurevisor.com/docs/attributes/) values. The instance keeps a context of its own, and each evaluation can add to it.

Set it when creating the instance:

```python
f = create_featurevisor({
    "datafile": datafile_content,
    "context": {
        "country": "nl",
    },
})
```

Add to it later with `set_context`, or replace it by passing `True` as the second argument:

```python
f.set_context({
    "userId": "user-4",
})

f.set_context(
    {
        "userId": "user-2",
        "country": "nl",
    },
    True,
)
```

Context passed to an evaluation is merged over the instance context for that call only:

```python
context = {
    "userId": "user-4",
    "country": "nl",
}

f.is_enabled("checkout", context)
```

`get_context()` returns the instance context, and `get_context({"country": "de"})` shows it merged with extra values without storing them.

Dates compare as portable timestamp strings or aware `datetime` values with a UTC offset. A date alone, such as `2026-12-24`, is midnight UTC of that day, on either side. A plain `date` or a naive `datetime` is not accepted. Offsets stay within 14 hours, years within 0001 and 9999 in UTC, and fractions are truncated to milliseconds.

## Check a flag

`is_enabled` reads a [flag](https://featurevisor.com/docs/flags/). Dutch users have the new `checkout`:

```python
context = {
    "userId": "user-4",
    "country": "nl",
}

if f.is_enabled("checkout", context):
    ...  # show the new checkout
```

## Get a variation

`get_variation` returns the [variation](https://featurevisor.com/docs/variations/) of a feature, or `None` if the feature is disabled or has none:

```python
variation = f.get_variation("pricing", context)

if variation == "treatment":
    ...  # show the new pricing
```

For `user-4` it returns `"control"`, and for `user-2` it returns `"treatment"`.

## Get a variable

`get_variable` reads a [feature variable](https://featurevisor.com/docs/variables/#feature-variables) with a feature key and a variable key. For `user-4`, the `netherlands` rule sets the buy button's label to `"Nu kopen"`:

```python
label = f.get_variable("buyButton", "label", context)
```

With a context as its second argument, it reads a [global variable](https://featurevisor.com/docs/variables/#global-variables) instead. `supportEmail` returns `"support-nl@example.com"` for `user-4`:

```python
email = f.get_variable("supportEmail", context)
```

A string second argument means a feature variable, and a dictionary means context for a global variable. The typed methods below follow the same rule.

Treat returned dictionaries and lists as read only. The SDK can share them with its datafile rather than copy them on every evaluation, so copy a value before changing it, and never change a datafile after passing it to the instance.

### Typed methods

Each typed method returns `None` when the value has a different type, and never converts it. `get_variable_integer` returns `None` for the string `"1"`, and `get_variable_boolean` returns `None` for `"true"`. A `bool` is never a number, although Python makes it an `int`.

`get_variable_number` reads a variable of [type `number`](https://featurevisor.com/docs/variables/#number) as a float, and also `double` in datafiles built before v4.

| Method                 | Returns                      |
| ---------------------- | ---------------------------- |
| `get_variable_boolean` | `bool`                       |
| `get_variable_string`  | `str`                        |
| `get_variable_integer` | `int`                        |
| `get_variable_number`  | `float`, whole or fractional |
| `get_variable_array`   | `list`                       |
| `get_variable_object`  | `dict`                       |
| `get_variable_json`    | Any JSON value               |

```python
settings = f.get_variable_object("checkoutSettings", context)
# {"currency": "EUR", "paymentMethods": ["card"]}
```

### Composed variables

Read a [composed global variable](https://featurevisor.com/docs/variables/#compose-values) like any other global variable. For a string `compose` alias, choose the getter for the source's type, such as `get_variable_string` for an alias of `supportEmail`. It returns what the source's own getter returns, including decoded JSON and `None`, with no wrapper or copy.

A composition is evaluated in this order:

1. A sticky value for the whole variable, which skips everything after it.
2. Root `conditions`. When they miss, no source is read and no override runs. The result is `disabledValue` when supplied, otherwise `None`, with reason `conditions_unmet`.
3. The sources, with their own sticky values, the context and modules taking part as usual.
4. The [overrides](https://featurevisor.com/docs/variables/#override-composed-values), which run as they do for any global variable.

Compositions have no `defaultValue` or `useDefaultWhenDisabled`. With no override match, the reason is `variable_composed`, and a match reports `variable_override_rule`, with `variableOverridePaths` listing every override that changed the value. Only the outer dictionary of a composition is fresh, so treat what it holds as read only.

Cycles, and chains of more than 256 dependencies, fail the whole evaluation. Python's recursion limit can stop a deep chain sooner: with the default limit of 1000, about 120 feature handoffs fit, depending on your own stack. Lint warns about chains deeper than 32, which fit comfortably.

## Default values

Pass `defaultVariationValue` or `defaultVariableValue` in the options for when an evaluation produces no value, such as a feature missing from the datafile:

```python
label = f.get_variable(
    "buyButton",
    "label",
    context,
    {"defaultVariableValue": "Buy"},
)
```

A default counts as given whenever the key is present, so `""`, `0`, `False` and `None` are all valid defaults.

A failed variation or variable returns the call's default whatever failed: a module's `beforeEvaluation` or `afterEvaluation`, the evaluation or its dependencies, a global variable's included. The detailed evaluation carries it too, with reason `error`, so `evaluate_variation`, `evaluate_variable`, the getters and observers agree. Without a default, a failed read returns `None`. A failed flag is `False`.

## Evaluate everything at once

`get_feature_evaluations` evaluates every loaded feature, or only the keys you pass:

```python
f.get_feature_evaluations(context, [
    "checkout",
    "pricing",
    "buyButton",
])
# {
#     "checkout": {"enabled": True},
#     "pricing": {"enabled": True, "variation": "control"},
#     "buyButton": {
#         "enabled": True,
#         "variation": "treatment",
#         "variables": {"label": "Nu kopen", "colour": "#2563eb"},
#     },
# }
```

`get_variable_evaluations` does the same for global variables:

```python
f.get_variable_evaluations(context, [
    "supportEmail",
    "checkoutSettings",
])
```

To see what is loaded without evaluating anything:

- `get_feature_keys()` lists every feature in the datafile, enabled or not.
- `get_variable_keys()` lists global variables, and `get_variable_keys("buyButton")` lists that feature's variables.
- `has_variations("pricing")` is `True` when a feature has variations, and `False` for an unknown feature.

### Hand results from server to client

Both results have the shape [sticky values](#sticky-values) take. A server can evaluate once per request and pass the results to the browser, so the first render matches what the server saw. The JavaScript SDK's [sticky values](https://featurevisor.com/docs/sdks/javascript/#hand-results-from-server-to-client) read them there.

## Sticky values

Sticky values take precedence over the datafile. Use them to keep a user's result fixed, to answer before a datafile has loaded, or in unit tests:

```python
f = create_featurevisor({
    "stickyFeatures": {
        "checkout": {"enabled": True},
        "pricing": {
            "enabled": True,
            "variation": "treatment",
        },
    },
    "stickyVariables": {
        "supportEmail": "support@example.com",
    },
})
```

A sticky feature can also set `variables`. Change sticky values later with `set_sticky_features` and `set_sticky_variables`. Both merge by default, and replace the whole map with `replace=True`:

```python
f.set_sticky_features(
    {
        "checkout": {"enabled": False},
    },
    replace=True,
)
```

Treat sticky maps as read only once given to an instance, and change them only through these methods.

## Update the datafile

`set_datafile` gives the instance a newer datafile, parsed or as a JSON string:

```python
f.set_datafile(datafile_content)
```

It returns `True` when the datafile is accepted, even if nothing changed, and `False` when it is rejected or the instance is closed. A rejected datafile leaves the previous one in place and is reported through [diagnostics](#diagnostics).

### Merge or replace

By default, the new datafile is merged into the current one:

- Its features, segments and global variables replace those with the same keys.
- Definitions it does not contain are kept.
- Its `revision` and `schemaVersion` are taken.

Pass `replace=True` to replace the current datafile entirely. Do this when refreshing a complete datafile, so definitions removed from it do not linger:

```python
f.set_datafile(datafile_content, replace=True)
```

Merging is what lets one instance hold datafiles for several [targets](https://featurevisor.com/docs/targets/), loaded as each part of the application needs them. See [Loading datafiles on demand](https://featurevisor.com/docs/use-cases/on-demand-datafiles/).

### Refresh on an interval

Fetch the datafile again every few minutes, scheduling the next attempt even when one fails:

```python
import json
import logging
import threading
from urllib.request import urlopen

def refresh_datafile():
    try:
        with urlopen(datafile_url, timeout=30) as response:
            f.set_datafile(json.load(response), replace=True)
    except Exception:
        logging.exception("Could not refresh datafile")
    finally:
        threading.Timer(5 * 60, refresh_datafile).start()

refresh_datafile()
```

A failed fetch keeps the previous datafile. `set_datafile` does not raise for an invalid datafile, it reports it through diagnostics. Cancel the timer when you stop, since `close()` does not cancel your timers or requests. Each accepted update emits [`datafile_set`](#datafile-set).

## Child instances

A server handles many users at once, so give each request a child with its own context:

```python
child = f.spawn({
    "userId": "user-4",
    "country": "nl",
})

child.is_enabled("checkout")
```

- The child copies the parent's context keys when it is spawned, and its own values win. Keys the parent adds later still reach it.
- Sticky values are not inherited. Pass `{"stickyFeatures": ...}` as the second argument when the child needs some.
- A child has the parent's evaluation methods, plus `get_context`, `set_context`, `set_sticky_features`, `set_sticky_variables`, `on` and `close`.
- `close()` removes the child's listeners, including the ones it registered on its parent.

## Events

`on` subscribes to an event and returns a function that unsubscribes.

### `datafile_set`

Emitted for every accepted datafile:

```python
def on_datafile_set(event):
    revision = event["revision"]
    previous_revision = event["previousRevision"]
    revision_changed = event["revisionChanged"]
    replaced = event["replaced"]
    features = event["features"]
    variables = event["variables"]
    segments = event["segments"]
    # evaluate the listed features and variables again

unsubscribe = f.on("datafile_set", on_datafile_set)
unsubscribe()
```

`replaced` says whether the datafile replaced the previous one or merged into it. `features` and `variables` list the keys whose results may have changed: those added, updated or removed, and those that depend on them through conditions, segments and composition sources, however indirectly. Evaluate those again and you have everything that changed.

`segments` lists the segments whose definitions were added, changed or, on a replace, removed. If a new datafile has the `netherlands` segment take Belgium too, `segments` is `["netherlands"]`, and `features` and `variables` include `checkout` and `supportEmail`, whose conditions read it. The first datafile lists every feature, global variable and segment. `sections` lists the changed entries of each [datafile section](#read-the-datafile-from-a-module), such as `schemas`.

### `context_set`

Emitted by `set_context`:

```python
def on_context_set(event):
    context = event["context"]  # the new instance context
    keys = event["keys"]  # the top level keys whose values changed

f.on("context_set", on_context_set)
```

`keys` compares values, so a key set again to the value it already holds is not listed. Starting from the instance context `{"userId": "user-4", "country": "nl"}`:

```python
f.set_context({
    "country": "de",
})
# keys: ["country"]

f.set_context({
    "country": "de",
    "plan": "paid",
})
# keys: ["plan"]

f.set_context({
    "userId": "user-4",
    "country": "de",
}, True)
# keys: ["plan"]
```

A replace also lists the keys it removed, as `plan` above. Dicts and lists compare item by item, and numbers by value, so `30` and `30.0` are the same while `True` and `1` are not, but a dict or list given again as the same object counts as changed, since it may have been changed in place.

### `sticky_features_set`

Emitted by `set_sticky_features`, with `features`, every feature that had a sticky value before the call or has one after it, and `replaced`:

```python
f.on("sticky_features_set", lambda event: print(event["features"]))
```

### `sticky_variables_set`

Emitted by `set_sticky_variables`, with `variables` and `replaced`:

```python
f.on("sticky_variables_set", lambda event: print(event["variables"]))
```

### `error`

Emitted for every diagnostic at `error`:

```python
f.on("error", lambda event: print(event["diagnostic"]["message"]))
```

## Diagnostics

The SDK reports what happens during evaluation as diagnostics, at one of five levels: `fatal`, `error`, `warn`, `info` and `debug`. By default, those at `info` and above go to the console with a `[Featurevisor]` prefix.

`debug` shows how each value was evaluated, which helps when a result surprises you. Set the level when creating the instance, or later:

```python
f = create_featurevisor({
    "logLevel": "debug",
})

f.set_log_level("warn")
```

The Python SDK does not report `condition_read_missing`, the optional `debug` diagnostic for a comparison that [reads its other side](https://featurevisor.com/docs/conditions/#compare-with-another-value) and finds nothing on one side.

To send diagnostics somewhere other than the console, pass a handler:

```python
def on_diagnostic(diagnostic):
    level, code, message = diagnostic["level"], diagnostic["code"], diagnostic["message"]
    # send to your observability system

f = create_featurevisor({
    "onDiagnostic": on_diagnostic,
})
```

Every diagnostic has `level`, `code`, `message` and a `details` dictionary. Values about an evaluation, such as `featureKey`, `variableKey`, `reason` and `evaluation`, are in `details`. `module`, `moduleName` and `originalError` say where an error came from, when known. A handler that raises stops neither other handlers nor evaluations.

### Evaluation errors

`conditions_parse_error` is an `error` diagnostic for malformed stringified conditions. It fires once per selector per datafile load, on first read for v4 datafiles and during `set_datafile` for v3 datafiles. Its `details` contain `conditions` with the raw string, `entityType` and `entityKey`.

Replacing an entity, either in a full replacement or a partial merge, allows its diagnostic to fire again. Retained entities do not repeat it.

The whole malformed selector evaluates to `False`, even under `not`, while other entities keep working and `set_datafile` returns `True` for an otherwise valid datafile. A malformed root gate is unmet and reports `conditions_unmet`. Handlers may evaluate the same entity again, since results are cached before they run.

`condition_unsupported` is a `warn` diagnostic for conditions written for a newer release than the SDK, such as an operator or a `valueFrom` source it does not know. Its `details` contain `entityType`, `entityKey`, `construct`, naming what the SDK did not know, and the datafile's `featurevisorVersion`. It fires once per definition and datafile, and a package's conditions, such as a schema's, report it too. The whole conditions block that holds the construct evaluates to `False`, even under `not`, as a parse failure does. Upgrade the SDK, or keep the construct out of the datafile with [`engines`](https://featurevisor.com/docs/targets/#applications-on-older-sdks) on its target.

Dependency cycles fail the whole evaluation with reason `error`. SDK evaluation errors return the ordinary false or `None` result, and other entities keep working.

## Evaluation details

The `evaluate` methods return how a value was reached, not only the value:

```python
f.evaluate_flag("checkout", context)
f.evaluate_variation("pricing", context)
f.evaluate_variable("buyButton", "label", context)
f.evaluate_variable("supportEmail", context)
```

For `user-4`, `evaluate_flag` returns:

```python
{
    "type": "flag",
    "key": "checkout",
    "featureKey": "checkout",
    "reason": "rule",
    "bucketKey": "user-4.checkout",
    "bucketValue": 89312,
    "ruleKey": "netherlands",
    "enabled": True,
}
```

Every evaluation has a `type`, a `key` and a `reason`. `key` names what was read: the feature's key for flags, variations and a feature's variables, the feature a [module](#modules) redirected to when it changed `featureKey`, and a global variable's own key. Others appear when they apply:

- `featureKey`, absent for global variables, so check for it before using it
- `bucketKey` and `bucketValue`, from 0 to 100,000, and the `ruleKey` that matched
- `enabled`, `variation` and `variationValue`
- `variableKey`, `variableValue`, `variableSchema` and `variable`, the global variable's definition
- `variableOverrideKey` and `variableOverrideIndex` when a keyed override matched, and `variableOverridePath` for a nested one
- `variableOverridePaths`, every override path matched in order, for [accumulating overrides](https://featurevisor.com/docs/mutations/#accumulate-overrides). The singular fields describe the last match
- `conditions` when a [root gate](https://featurevisor.com/docs/conditions/) stopped the evaluation
- `error` when evaluation failed
- `details`, a package's own answer, in an evaluation whose `type` is the package's, such as a [schema](#schemas) validation's

### Evaluation reasons

[Test specs](https://featurevisor.com/docs/testing/) can assert them.

| Reason                        | Meaning                                                                          |
| ----------------------------- | -------------------------------------------------------------------------------- |
| `feature_not_found`           | The feature is not in the datafile                                               |
| `disabled`                    | The feature is disabled                                                          |
| `no_variations`               | A variation was requested from a feature without variations                      |
| `variation_disabled`          | A disabled feature returned its `disabledVariationValue`                         |
| `variable_not_found`          | The feature variable or global variable is not in the datafile                   |
| `variable_default`            | The variable returned its default value                                          |
| `variable_composed`           | A global variable read its composition sources with no override match            |
| `variable_disabled`           | A disabled feature returned the variable's disabled value                        |
| `variable_override_variation` | A feature variable override matched inside a variation                           |
| `variable_override_rule`      | A feature variable override or global variable override matched                  |
| `conditions_unmet`            | Root conditions did not match. See `conditions`                                  |
| `no_match`                    | No rule, allocation or variation matched, or the bucket fell outside the rollout |
| `forced`                      | A `force` entry supplied the result                                              |
| `sticky`                      | A sticky value supplied the result                                               |
| `rule`                        | A matching rule supplied the result                                              |
| `allocated`                   | Bucketing allocated the result                                                   |
| `error`                       | Evaluation failed. See `error`                                                   |

## Modules

A module hooks into evaluation. It can change the context before an evaluation, change the result after it, see every result the caller gets, or decide how users are bucketed. Every part is optional:

```python
def setup(api):
    api["onDiagnostic"](lambda diagnostic: ..., {"logLevel": "warn"})
    api["reportDiagnostic"]({
        "level": "info",
        "code": "module_ready",
        "message": f"Ready for revision {api['getRevision']()}",
    })

audit_module = {
    "name": "audit",
    "setup": setup,
    # type, featureKey, variableKey and context
    "beforeEvaluation": lambda options: {
        **options,
        "context": {**options["context"], "plan": "paid"},
    },
    "afterEvaluation": lambda evaluation, options: evaluation,
    # source and context
    "observeEvaluation": lambda evaluation, options: None,
    "bucketKey": lambda options: options["bucketKey"],
    # between 0 and 100,000
    "bucketValue": lambda options: options["bucketValue"],
    "close": lambda: None,
}
```

Every evaluation runs four phases, once each: every module's `beforeEvaluation` in registration order, the evaluation itself, every module's `afterEvaluation`, then every module's `observeEvaluation`. That holds for flags, variations, both kinds of variable and a package's evaluations, such as a [schema](#schemas) validation, whose `type` is `schema` and whose `key` is the schema's, with no `featureKey`. A variable evaluation without a `featureKey` is a global one. Check `type` before reading or changing the rest. Snake case keys, such as `before_evaluation` and `observe_evaluation`, work too.

- `beforeEvaluation` returns the options, changed or not. To change them, return new ones, with a new `context` when it changes, such as `{**options, "context": {**options["context"], "plan": "paid"}}`, and never write into the ones you got, since the evaluations of one call share them and a phase that fails can undo only what was returned. When one module raises, or returns anything but a dictionary, none of the phase's changes apply, and the evaluation fails with reason `error`, named as asked, its error naming the module. Whatever a module returns, the evaluation reads the instance's own datafile, diagnostics and modules.
- `afterEvaluation` returns the evaluation. To change it, return a new dictionary, such as `{**evaluation, "enabled": False}`, rather than writing into the one you got, since a package may share parts of its answer. Returning anything but a dictionary, `None` included, fails the evaluation, as raising does. A new dictionary without a `key` gets the one the evaluation had, on a copy, before anything observes it. It runs only for an evaluation that completes, so it never gets one that failed.
- `observeEvaluation` sees what the caller gets, errors included, once the evaluation and its dependencies are done, and what it returns is ignored. `options["source"]` is `"application"`, `"dependency"` for a read another evaluation asked for, or `"bulk"` for the reads `get_feature_evaluations` and `get_variable_evaluations` make, a child's included, and `options["context"]` is the context after every `beforeEvaluation`. The evaluation is the caller's own, so read it and never change it. One that raises changes nothing, the modules after it still observe, and it is reported once per module and datafile as `module_observer_error`, at `error`. An observer that calls a getter observes that read too, as `"application"`, so guard against reading again from inside it.

A module's hooks are read when it is added, so a hook set on a module afterwards never runs: remove the module and add it again instead. Its name is held from when it is added until its `setup` returns, so another module of that name, added meanwhile by its `setup`, a diagnostic handler or another thread, is refused as `duplicate_module` and never sets up. `KeyboardInterrupt`, `SystemExit` and other exceptions that are not an `Exception` pass through every phase untouched.

The before evaluation and after evaluation phases each use the module membership at the start of that phase, and the bucket key and bucket value phases each use their own. Adding or removing a module during a phase does not change the iteration already in progress. The observe phase reads its observers when it starts, so a module added during an evaluation, by a module or a diagnostic handler, observes that evaluation.

If `setup` raises, the module is not registered. The SDK removes the diagnostic subscriptions it made, reports `module_setup_error`, and calls its `close` if it has one.

### Dependency evaluations

[Conditions](https://featurevisor.com/docs/conditions/) and [composition members](https://featurevisor.com/docs/variables/#compose-values) are evaluated through modules too. Their options include `dependencyOf`, naming the requesting evaluation by `type`, `featureKey` and `variableKey`. `dependencyPurpose` is `"condition"` for an eligibility check and `"composition"` for a consumed member value. Direct calls have neither.

When tracking consumed evaluations, skip eligibility checks, not every read with `dependencyOf`, since a variation read through a composition can be an experiment exposure. Within one call, repeated reads with the same inputs, purpose and requester are memoized, so callbacks can run fewer times than there are reads. Return the same result for the same input during one evaluation, and pass values that change through the context. The memo keys numbers, text, dates, times, `UUID`, `Enum`, `Decimal` and `timedelta` values and any mapping, sequence or set by what they hold, up to 10,000 values in a context, and a subclass of text or a number, such as a text enum, by its class too. A list or map of text, whole numbers, booleans and `None`, or of floats alone, is keyed without a call per value, so a context of thousands of them costs a fraction of a millisecond. A larger context, or one holding a value of a class the SDK does not know, such as an object of your own, is not memoized, so its repeated reads run every phase each time. It is not memoized either when the datafile, the context or the sticky values change while a read is evaluated, on another thread or from a callback such as a module's. A dependency is then evaluated, and so seen by modules, twice. The answers are always right. The memo does not check the context again after a read, so a module returns a new context and never writes into the one it gets.

A dependency is observed as an evaluation of its own, with source `"dependency"`, before the evaluation that asked for it, once for each evaluation that reads it, since a module may answer it differently for each. One that fails is not observed, since its failure fails the evaluation that asked for it.

### Register a module

Pass modules when creating the instance, or add them later:

```python
f = create_featurevisor({
    "modules": [audit_module],
})

remove = f.add_module(tracking_module)

# later
remove()
f.remove_module("audit")
```

### Read the datafile from a module

A package, such as [schemas](#schemas), reads the datafile through the API `setup` receives:

- `get_entry(section, key)` returns an entry of a section, a top level key besides Featurevisor's own whose value is an object, such as `schemas`. Treat it as read only. `get_entry_keys(section)` lists a section's keys.
- `get_generation()` counts what evaluations read: the number grows with every new datafile, context, sticky value and module, before any listener hears of the change. A package that keeps what it worked out keeps this number beside it, and works it out again once the number is another.
- `match_conditions(conditions, context, options)` answers the package's own conditions with the instance's engine, segments and feature leaves included. `options["readers"]` answer leaves only the package knows, such as `input`, returning `featurevisor.conditions.MISSING` for no value. [`valueFrom`](https://featurevisor.com/docs/conditions/#compare-with-another-value) reads either side from them, `{"input": "email"}`, or from the context and variables as any comparison does, so an attribute compares with a field, and a field with a global variable. A condition that cannot be answered does not match and reports `condition_match_error` or `evaluation_error`, and one the SDK does not know reports `condition_unsupported`.
- `evaluate({"type": ..., "key": ..., "context": ...}, callback)` answers for the package's own entry as a getter answers for a flag, through every phase. Every module's `beforeEvaluation` runs first, with `type` and `key` naming the entry, and the conditions the callback answers with `scope.match_conditions(conditions, readers)` read the context the modules leave, in one dependency session. The callback returns `{"reason": ..., "details": ...}`. The SDK builds a new evaluation from it, named by the request's `type` and `key` whatever a module's options say, runs `afterEvaluation` on it, hands it to observers and returns it, so build the package's result from what comes back.
- `scope.read(source)` reads a value as a condition's `valueFrom` does, in the same session: `{"attribute": "country"}`, or a global variable or a feature's variable such as `{"variable": "limit"}` and `{"feature": "checkout", "variable": "limits", "path": ["rows"]}`, with sticky values and modules. It answers `featurevisor.conditions.MISSING` when there is no value, which a `None` is not. A read that fails reports `evaluation_error` and answers `MISSING` in `read`, and fails the whole of `evaluate`, as a condition does.
- An exception in any phase, the callback's own included, or a condition that cannot be answered, such as a dependency cycle, answers reason `error` with the `error` and one `evaluation_error` [diagnostic](#diagnostics), which every diagnostic handler hears, the calling module's own included. Once a condition has failed, every later `scope.match_conditions` raises the same error, so a callback that catches cannot answer in part. A callback that answers no reason, or answers `error` instead of raising, answers `error` too.
- `read({"type": ..., "key": ..., "context": ...}, callback)` reads the entry without answering for it, such as describing a form field: `beforeEvaluation` and the scope as `evaluate` has them, the callback's result returned as it is, no `afterEvaluation` and nothing observed. A condition that fails there reports `evaluation_error` and fails only itself. `read` is what `evaluate` was before 4.3.0.

Feature and variable leaves reach modules as dependencies, with `dependencyOf` naming the package's entry. A module with no evaluation callbacks, such as a package's, costs evaluations nothing. Package evaluations are experimental, so this API may change in a minor release.

## Schemas

Schemas validate data against the [schemas](https://featurevisor.com/docs/schemas/#validate-application-data) your datafiles deliver, with the instance you already have. Rules, messages and conditions are the same as in `@featurevisor/schemas` in JavaScript, and every SDK answers alike. Where Python has a more natural spelling, it uses it: snake case names, `None` for no value and `async` coroutines for checks that wait.

Schemas are experimental, so their API may change in a minor release. [What stays the same](https://featurevisor.com/docs/schemas/#what-stays-the-same) lists what only a major release changes.

The examples validate `signUp` as [Test the rules](https://featurevisor.com/docs/schemas/mutations/#test-the-rules) shows it whole. It words a few issues itself and gives no field a title. Where an example reads annotations or choices, it adds those of [Schema annotations](https://featurevisor.com/docs/schemas/annotations/), and says so.

### Create a schemas instance

The schemas package is the `featurevisor.schemas` subpackage, installed with the SDK and released with the same version. Create it from the SDK instance, not from a child, and pass a child's context to the call instead. Call it `s`, as the SDK instance is `f`:

```python
from featurevisor.schemas import create_schemas

s = create_schemas(f)
```

It holds no copy of the schemas. Every call reads the datafile `f` has now, so a [new datafile](#update-the-datafile) applies at the next validation. Validate once `f` has its datafile, as you would evaluate flags. Compiled schemas are kept until a datafile changes them, and an instance and its handles are safe to use from many threads.

### Validate a value

```python
value = {
    "email": "user-1@example.com",
    "confirmEmail": "user-1@example.com",
    "displayName": "A",
    "country": "nl",
    "accountType": "personal",
}

result = s.validate("signUp", value)

if not result.valid:
    ...  # show result.issues beside the form's fields
else:
    ...  # send or store result.value
```

- `s.validate(key, value)` returns a `SchemaResult` with the `value` and its `issues`. It never coerces, fills defaults or strips keys the schema allows. `result.to_dict()` is [Standard Schema's](https://standardschema.dev) shape that every SDK writes, `{"value": ...}` when it passes and `{"issues": [...]}` when it fails.
- `value` is [what was checked](https://featurevisor.com/docs/schemas/#send-what-was-checked), the value as the rules [read it](https://featurevisor.com/docs/schemas/#read-what-people-enter): without what is empty or left out, and with text trimmed. With nothing to leave out or trim, it is the value you gave, a dataclass or a pydantic model included, and what you gave never changes. A result that failed holds the value you gave, to show again as it was typed.
- `s.is_valid(key, value)` returns a boolean, where you need no value back.
- `s.parse(key, value)` returns that same `value`, or raises a `SchemaError`, for a server or a script that wants a value or a stop. Python keeps the dictionaries and lists the package works with, so a typed value is yours to build from them.
- All three take a context as a third argument, by position or as `context=`, merged over the instance's, for the [conditions](https://featurevisor.com/docs/schemas/mutations/#read-the-context) a schema's rules read.
- A validation runs as the schema's own evaluation, through every [module](#modules) phase, with `type` `schema` and the schema's `key`. Context a module adds reaches every condition, as it does for flags. Its `reason` is `valid`, `invalid` or `schema_not_found`, and its `details` hold `valid`, the schema's `hash` and each issue by its `path`, `code` and `mutation`, never a value or a message. The result follows what `afterEvaluation` returns: `valid` passes the value, and `error`, or `invalid` with no issues, fails it closed with one `refineError`. A condition that fails, such as one reading a dependency cycle, fails the value closed too. Describing a field, its constraints and choices, is a read that nothing observes.
- `s.keys()` lists the schemas the datafile has, in name order by code point, and `s.has(key)` says whether it has one.

A lookup keyed by a field that has no value yet waits for it with no issue and no diagnostic, unless `ifMissing` gives a value. A key the datafile does not have [fails closed](#when-validation-fails-closed): every value fails, with one `schemaNotFound` issue, and a `schema_not_found` [diagnostic](#diagnostics) at `warn`, once per key until the next datafile. A target that forgot to deliver a schema is noticed rather than letting everything through.

A `SchemaError` has the schema's key in `schema`, its `issues`, and `flattened`, the issues by field, so one handler answers every bad request:

```python
from featurevisor.schemas import SchemaError

@app.post("/sign-up")
def sign_up_endpoint(body: dict):
    try:
        value = s.parse("signUp", body)
    except SchemaError as error:
        raise HTTPException(status_code=400, detail=error.flattened.to_dict())

    return create_account(value)
```

### Read the issues

Every issue has a `message`, a `path` of object keys and list indices, the `code` of the rule that failed, its `params`, and the `schema` validated. `issue.to_dict()` is the JSON every SDK writes for it, and `issue.field` gives the path as a form names a field, such as `items.0.name`:

```python
result.issues[0].to_dict()
# {
#     "message": "Use at least 2 characters",
#     "path": ["displayName"],
#     "code": "minLength",
#     "params": {"minLength": 2, "length": 1},
#     "schema": "signUp",
# }
```

Validation reports every issue it finds, so a form can mark every field at once. This message is the schema's own, from its [messages](https://featurevisor.com/docs/schemas/#word-the-issues). An issue the schema does not word has a default message in English. It names the path and what it found, such as `Value at "displayName" must be at most 40 characters long (got 41).`, or the field's [title](https://featurevisor.com/docs/schemas/annotations/#title-the-fields) where it has one, `Display name must be at most 40 characters long.`, with the title in `params["title"]` too. A list's item without a title of its own takes its list's, the nearest list's where lists nest, so `Allowed domains is not in the expected format.` names the list. An issue whose rule a [mutation](https://featurevisor.com/docs/schemas/mutations/) set names that in `mutation`, which `to_dict()` leaves out when no mutation did.

| Code                                   | Raised when                                                                          | Params                                                                                                           |
| -------------------------------------- | ------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------------------------------------------- |
| `type`                                 | The value has another type                                                           | `type`, `received`                                                                                               |
| `const`, `enum`                        | The value is not one allowed                                                         | `const`, or `options` and `titles`, or `optionSource`                                                            |
| `minimum`, `maximum`                   | A number is out of range                                                             | The limit and `value`                                                                                            |
| `exclusiveMinimum`, `exclusiveMaximum` | A number is at or past a limit it must stay within                                   | The limit and `value`                                                                                            |
| `multipleOf`                           | An integer is not a whole multiple                                                   | `multipleOf` and `value`                                                                                         |
| `minLength`, `maxLength`               | A string is too short or too long                                                    | The limit and `length`                                                                                           |
| `pattern`, `format`                    | A string has the wrong shape                                                         | `pattern` or `format`                                                                                            |
| `minItems`, `maxItems`                 | A list has too few or too many items                                                 | The limit and `count`                                                                                            |
| `uniqueItems`                          | A list repeats an item                                                               | `index` of the first repeat                                                                                      |
| `required`, `additionalProperties`     | A key is missing, or there is one it does not allow                                  | `key`, and `dependentOn`, the key that [brings it](https://featurevisor.com/docs/schemas/#require-keys-together) |
| `oneOf`                                | No branch matches, or more than one does                                             | `matches`                                                                                                        |
| `refine`                               | An `issues` entry matches, or a [check in code](#check-in-code) fails                | `refine`, the entry's key, and the entry's own `params`                                                          |
| `refineError`                          | A check in code raises, a limit has no value, or the schema itself cannot be applied | `refine`, for a check in code                                                                                    |
| `schemaNotFound`                       | The datafile has no such schema or field                                             | `schema`, and `field`                                                                                            |

A `required` issue's path is the missing key's, and an `additionalProperties` issue's is the extra key's, so a form shows both beside the field they are about. `IssueCode` holds the codes as constants, such as `IssueCode.REQUIRED` and `IssueCode.MIN_LENGTH`, which are the strings themselves.

`flatten_issues` groups the messages by field, in the shape of Zod's `flattenError`, for showing them without a form library. `result.flattened` does it for a result, and `to_dict()` writes the JSON, `formErrors` and `fieldErrors`:

```python
from featurevisor.schemas import flatten_issues

flatten_issues(result.issues).to_dict()
# {
#     "formErrors": [],
#     "fieldErrors": {
#         "displayName": ["Use at least 2 characters"],
#     },
# }
```

Validation promises no order. `order_issues` sorts issues as people read the form, by a handle's fields in their [order](#read-annotations), for a summary at the top or for focusing the first field with one:

```python
from featurevisor.schemas import order_issues

first, *rest = order_issues(result.issues, s.get("signUp"))

first.field  # "displayName"
```

Both take any issue with a `path` and a `message`, so one your server answers with goes beside its field like the rest. `SchemaIssue.of(path, code, message)` builds one, with an empty `schema` and no `params`, such as "That email is registered" from a unique index:

```python
from featurevisor.schemas import SchemaIssue

taken = SchemaIssue.of(["email"], "taken", "That email is registered")
ordered = order_issues([taken, *result.issues], s.get("signUp"))

flatten_issues(ordered).to_dict()
```

### Get a handle

A handle is one schema as an object your code holds: it validates, and describes the schema's fields, constraints, choices and annotations for a form. `s.get(key)` gives one:

```python
sign_up = s.get("signUp")

sign_up.validate(value)
# the same result as s.validate("signUp", value)
```

A handle is stable and reads the current datafile whenever it is used, so keep one for the life of the application. Asking `s.get` again for a key gives the same handle, and one with `messages`, `refine` or `option_sources` is made again each time.

| Member                                      | What it is                                                                                                         |
| ------------------------------------------- | ------------------------------------------------------------------------------------------------------------------ |
| `validate`, `is_valid`, `parse`             | As on `s`, without the key, with the context as the second argument                                                |
| `avalidate`, `ais_valid`, `aparse`          | The same, awaiting your [checks in code](#check-in-code)                                                           |
| `field(path)`                               | The handle of one field, such as `field("displayName")`                                                            |
| `fields`                                    | An object's fields' handles, in [order](#read-annotations), each with its `name`                                   |
| `constraints`, `field_constraints`          | HTML validation attributes, `field_constraints` by field path on an object, [below](#read-constraints-and-choices) |
| `options`, `field_options`, `option(value)` | Its choices, `field_options` by field path on an object, and one choice by value                                   |
| `render_as`                                 | What its rules say the field renders as, such as `"select"`                                                        |
| `annotations`                               | Its [annotations](#read-annotations)                                                                               |
| `starting_values(saved)`                    | The values [a form starts with](#start-a-form)                                                                     |
| `from_form_data(data)`                      | A value read from [form data](#read-form-data)                                                                     |
| `with_input(input)`                         | The same handle with an [input](#follow-the-values-typed-so-far), such as the values typed so far                  |
| `excluded`                                  | Whether the field [does not apply](#leave-out-what-does-not-apply) now                                             |
| `payload`                                   | With an input, that input [as the rules read it](#leave-out-what-does-not-apply)                                   |
| `progress`                                  | The fields required now, and those [without a value](#show-what-is-left)                                           |
| `reads`                                     | The fields its rules and checks in code read                                                                       |
| `dependents(path)`                          | The fields to [validate again](#validate-again-at-the-right-time) when one changes                                 |
| `version`                                   | Text that changes when the same value could [validate otherwise](#validate-again-at-the-right-time)                |
| `subscribe(listener)`                       | A call when `version` [changes](#listen-for-changes)                                                               |
| `hash`                                      | Text the build writes, which changes with the schema or what its conditions read                                   |
| `key`, `path`, `name`                       | The schema's key, and the field's path and own name                                                                |

`field` takes a field name as form libraries write it: `address.city`, `items.0.name` or `items[0].name`, and `items[].name` for every item alike, or a whole number for a row. A key a path would read otherwise, such as one with a dot or a bracket, an empty one, `*` or digits, is written quoted, `labels["member.joined"]`, everywhere a path is written: an issue's `field`, the keys of flattened issues, `reads`, `dependents`, `progress`, constraints and messages. The reader takes escaped quotes and a `]` inside the quotes. It follows references, and goes into a nullable object and the [branches one field tells apart](https://featurevisor.com/docs/schemas/#tell-objects-apart). It stops at any other `oneOf`. A field's handle reports issues with paths relative to the field, and a path the schema lacks fails closed with `schemaNotFound`.

Form libraries validate an empty field by passing no value, and Python has none apart from `None`. So a field's handle reads `None` as the rules read it, as missing, as [Count an empty input as missing](https://featurevisor.com/docs/schemas/#count-an-empty-input-as-missing) says, unless the field says `blank: value`. `sign_up.field("taxId").validate(None)` passes, `sign_up.field("displayName").validate(None)` reports `required`, since `signUp` requires a display name, and `sign_up.field("password").validate(None)` reports `type`, since its `blank: value` keeps null as a value, which is not text. `required` holds the keys it lists whatever `properties` holds, so an object with only `additionalProperties`, or none of either, still reports each missing key.

Before the datafile has arrived, or when its target does not deliver the schema, `hash` is `None`, so a form can wait for it.

A few members are this SDK's own conveniences, which the JavaScript package does not have: `issue.field`, `result.flattened`, `constraints.attributes()`, `option.title` and `info.read(path)` in a [check in code](#check-in-code).

### Read constraints and choices

`constraints` are named after HTML attributes, and `field_constraints` gives them by field on an object. `to_dict()` writes them as JavaScript names them, `minLength`, `maxLength`, `min`, `max`, `step` and `multiple`, leaving out what is unset:

```python
{path: found.to_dict() for path, found in sign_up.field_constraints.items()}
# {
#     "email": {"required": True},
#     "confirmEmail": {"required": True},
#     "displayName": {"required": True, "minLength": 2, "maxLength": 40},
#     "password": {"minLength": 8},
#     "country": {"required": True},
#     "accountType": {"required": True},
#     "taxId": {},
#     "referredBy": {"minLength": 2},
#     "invites": {"multiple": True},
# }

sign_up.field("displayName").constraints
# FieldConstraints(required=True, min_length=2, max_length=40, min=None, max=None, step=None, multiple=False)

sign_up.field("displayName").constraints.attributes()
# {"required": True, "minlength": 2, "maxlength": 40}, for a template
```

- `required`, when the key is required, so an input left empty fails
- `min_length` and `max_length`, from the same rules on a string
- `min` and `max`, from a number's limits, so an `integer` with `exclusiveMinimum: 0` has `min` of 1
- `step`, for an `integer`: its `multipleOf`, or 1. A `number` has none, and a number input without one refuses `1.2`, so write `step="any"` before the constraints
- `multiple`, for a list, such as a multiple select, with its `min_items` and `max_items` where it has them, so a form can stop adding rows at the limit and count them

An input left empty fails only some fields. A nullable field reads it as `None`, an unchecked box as `False` and a list with nothing chosen as `[]`, so those leave `required` out. `pattern` is left out too, since browsers compile patterns their own way, and validation still checks it.

`options` lists a field's choices in the order of its rules, each with what its [annotations](https://featurevisor.com/docs/schemas/annotations/#label-the-choices) say, and `option(value)` finds one, for showing a value saved earlier. With the choices of [Schema annotations](https://featurevisor.com/docs/schemas/annotations/) for `country`:

```python
country = sign_up.field("country")

[option.to_dict() for option in country.options]
# [
#     {"value": "nl", "title": "Netherlands"},
#     {"value": "de", "title": "Germany"},
# ]

country.option("nl").title  # "Netherlands"
country.option("fr")  # None
```

A field without choices has none, so `sign_up.field_options.get("country", [])` is safe, and a schema the datafile lacks has no constraints and no choices, so a form renders before its datafile arrives.

`render_as` answers the switch every generic form writes, from the field's rules alone, and `RenderAs` holds the answers as constants:

| `render_as`             | From                                              |
| ----------------------- | ------------------------------------------------- |
| `"text"`                | `type: string`, or a nullable one                 |
| `"date"`, `"date-time"` | A string with that `format`                       |
| `"version"`             | A string with `format: semver`                    |
| `"number"`              | `type: integer` or `type: number`                 |
| `"boolean"`             | `type: boolean`, or `const: true`                 |
| `"select"`              | Any other `enum`, `const` or `oneOf` of constants |
| `"multiselect"`         | A list whose items are choices                    |
| `"object"`, `"list"`    | An object, or any other list                      |

Any other `oneOf` has no `render_as`, and the handle answers `None`. Your own annotation, such as `input: select`, still wins over it.

### Read annotations

A handle's `annotations` are its node's own, and `fields` gives an object's fields in its `order`. With the annotations of [Schema annotations](https://featurevisor.com/docs/schemas/annotations/):

```python
sign_up.annotations["title"]  # "Create your account"
sign_up.field("email").annotations["placeholder"]  # "user-1@example.com"
sign_up.field("country").annotations["default"]  # "nl"

[field.path for field in sign_up.fields]
# ["displayName", "email", "country", "accountType", "address", ...]
```

The three fields `order` lists come first, and the rest follow in name order by code point, as in every SDK.

Each field from `fields` is the handle `field` gives, with its own `name` and its `path`, the name form libraries, issues and `flatten_issues` all use. An object field's `fields` follow its own [`order`](https://featurevisor.com/docs/schemas/annotations/#order-nested-fields), a referenced schema's included, and a handle from `with_input` follows the mutations that [change it](https://featurevisor.com/docs/schemas/annotations/#change-the-order-by-condition). `readOnly` on an object reaches the fields inside it. A field or schema the datafile lacks has no annotations, `{}`. [Schema annotations](https://featurevisor.com/docs/schemas/annotations/) writes them.

### Start a form

`starting_values` gives the values a form starts with, each field's [`default`](https://featurevisor.com/docs/schemas/annotations/#start-a-field-with-a-value), and `starting_values(saved)` puts a saved record's own values over them:

```python
sign_up.starting_values()
# {"country": "nl"}

sign_up.starting_values({
    "id": 7,
    "displayName": "Ada",
    "accountType": None,
})
# {"country": "nl", "displayName": "Ada"}
```

- A key the schema does not have is left out, such as the record's `id`, since it would fail the whole form.
- A field saved as `None` starts empty, never from its default, so nobody's cleared answer comes back. A record that is `None` itself is no record, and starts from the defaults.
- A default follows the [mutations](https://featurevisor.com/docs/schemas/mutations/) that match, in the context and for the values the form starts with. Pass the context second, by position or as `context=`, for another context.
- A saved optional object that holds no value at all starts as nothing saved, while one that holds only excluded values keeps them. An object the object around it does not require, and nothing was saved for, is left out even where defaults inside it would fill it, so an optional group starts only from a saved record.
- `sign_up.field("invites[]").starting_values()` is what a new row of a list starts with.

It checks nothing and changes nothing you give it. Values you saved come back as they are, and defaults share nothing with the datafile. Before the datafile has arrived it gives `{}`.

### Follow the values typed so far

Without an input, a handle's constraints and choices apply only the mutations whose conditions read none, answered with the instance's context. `with_input(input)` gives the same handle with an input, such as a form's values, and the [mutations](https://featurevisor.com/docs/schemas/mutations/) that match it applied. A tax ID then shows as required once a business account is chosen, before anything is sent:

```python
values = {
    "accountType": "business",
    "country": "nl",
}

sign_up.field("taxId").constraints.required  # False
sign_up.with_input(values).field("taxId").constraints.required  # True
```

Every member follows the input, at every depth: `constraints`, `options`, `render_as`, `annotations`, `fields` and `field`. Make one where you render rather than keeping one, and never change the input it was given, since it answers for the input as it is now. A view follows the instance's context too, so after `f.set_context({"plan": "paid"})` its `constraints` give the display name a `max_length` of 80, from the `longerNames` mutation. `with_input(values, context)` takes another context over it. On a field of a view, `with_input` keeps the view's whole input and replaces only that field's value, so the mutations of the objects around it still read the rest, and a field's handle from a view validates its value in its place with the `issues` entries of the objects around it that are about the field or inside it, judged on the whole input, with paths that start at the field. A field's handle with no view around it has no input to judge them on, and nothing around it makes the field excluded, so it is judged rather than let through. `reads` lists the fields that the conditions of a handle's mutations and issues read, so a form can render again only when one of them changes. For `signUp`, that is `["accountType", "country", "confirmEmail", "email", "displayName", "invites[].admin"]`.

### Leave out what does not apply

A field the schema [excludes](https://featurevisor.com/docs/schemas/#leave-out-what-does-not-apply) stays in `fields`, so your form chooses whether to hide it or keep its place. `excluded` says which, and `payload` is the input as the rules read it. `signUp` leaves the tax ID out of a personal account:

```python
view = sign_up.with_input({
    "email": "user-1@example.com",
    "displayName": "Ada",
    "accountType": "personal",
    "taxId": "NL123456789B01",
})

[field.name for field in view.fields if not field.excluded]
# every field but taxId

view.payload
# {"email": "user-1@example.com", "displayName": "Ada", "accountType": "personal"}
```

An optional object that holds no value once read is not there either, so a group nobody filled in asks for none of its fields, while a value of `False` or `0` is a value. A list's rows and an open object's values are values, so they are never absent. `payload` also leaves out what is empty and trims what the schema trims, and the fields of a variant the input has not chosen. It validates nothing, so it suits a draft, or a form library that submits its own copy of the values. Outside a view, and for a field that is not there, it is `None`.

To send or store a value, use what `validate` or `parse` returns, which leaves out the same and passed every rule, as [Send what was checked](https://featurevisor.com/docs/schemas/#send-what-was-checked) explains. Nothing checks an excluded field, and a request can hold anything in one, so never store the body itself.

### Show what is left

`progress` lists every field required now, and those of them without a value, for "2 of 6 filled" or a list of what is missing. It follows the values, inside the objects and rows they hold, and validates nothing:

```python
progress = sign_up.with_input({
    "accountType": "business",
    "displayName": "Ada",
}).progress

progress.required
# ("email", "confirmEmail", "displayName", "country", "accountType", "taxId")

progress.missing
# ("email", "confirmEmail", "country", "taxId")
```

`progress` counts the fields that take a value, and never an object: a required object's own required fields count instead, whether it holds a value yet or not. A field is missing when it has no value, when its value is a choice a lookup took away, when it is a list with nothing in it, or when its value, or every item of a list of choices, is no longer one of its choices. `progress.to_dict()` writes both as lists. An object's keys come in the order `required` lists them, then those `dependentRequired` brings, and then what the fields hold, by field name in order of code points, rows by index, and an open object's other keys by name. A schema that holds itself counts at every depth the values reach.

### Validate again at the right time

One field's change can make another wrong. `dependents` gives the fields to validate again when a field changes, whether or not the rules that read it match now, so a form checks those and no others:

```python
sign_up.dependents("accountType")  # ["taxId"]
sign_up.dependents("email")  # ["confirmEmail", "displayName"]
sign_up.dependents("invites.2.admin")  # ["invites.2.name"]
```

A row's field gives that row's fields, and a key of an object that takes any key gives that key's, so `labels.nl.text` answers `labels.nl.note`.

What a [check in code](#check-in-code) or an [option source](#options-from-your-application) says it reads is in `reads` too, and the field it checks is one of their dependents. So a city looked up by country is looked up again when the country changes.

`dependents` keeps one promise: validate the field that changed and those it names, and every issue is right again. Some of the names can surprise:

| When this changes                    | This is a dependent                           | Why                                                 |
| ------------------------------------ | --------------------------------------------- | --------------------------------------------------- |
| `lines.0.qty`                        | The field of a check that reads `lines`       | What is inside a list or a group is part of it      |
| `other.city`                         | A field required while `other` exists         | Filling in the city makes the group exist           |
| `address.city`, in an optional group | `address.zip`, which the group requires       | A group nobody filled in requires nothing           |
| `tags.0`                             | `tags`, when its items may not repeat         | The list holds that issue, not the item             |
| `country`, which sets postcode rules | The field of a check that reads the postcode  | A check waits while a field it reads is malformed   |
| `invites.0.email`                    | `invites[].email`, checked for a unique email | A check's field keeps its `[]`, for every other row |
| Any field                            | `""`, when a check has no path                | It judges the whole value                           |

It names what reads the field itself first, then what reads the groups around it, the nearest first, then what reads the fields inside it, and last the fields of checks in code. It leaves out the fields at or inside the one that changed, since validating it covers them.

The rules can change while a form is open too. `version` changes when the same value could validate otherwise: with a datafile that changes the schema, and with what its rules read outside the value in the handle's context, such as a limit your application fetched late. It changes with a datafile that keeps its revision too, when it changes a segment, flag or variable the rules read. It is the schema's hash and a digest of what those reads answer, so a locale nothing reads keeps it, and no attribute's value is in it in clear. Validate again when it does:

```python
order = s.get("order")
before = order.version

f.set_context({"depositLimit": 500})

order.version == before  # False
```

`hash` is the hash the build wrote for the schema, or `None` when the datafile has no such schema.

### Choose the messages

`messages` on `create_schemas` words every schema's issues, per code, as a template or a function of the params and the info:

```python
s = create_schemas(
    f,
    messages={
        "required": "This field is required",
        "maxLength": lambda params, info: f"{params['length']} of {params['maxLength']} characters",
    },
)
```

A second argument to `s.get` words one form, in the shape a schema's [messages](https://featurevisor.com/docs/schemas/#word-the-issues) take. Keep the handle for the life of the application:

```python
leaderboard = s.get("signUp", messages={
    "displayName": {
        "maxLength": "Names on the leaderboard fit {maxLength} characters",
    },
})
```

A key that holds a map is a field's path, as [`field`](#get-a-handle) reads one, so `{"address.city": {"required": "Which city?"}}` words the same field as `{"address": {"city": {"required": "Which city?"}}}`, and an item is `[]` at any index. A key that holds a message is an issue code.

For each issue, the first of these that words it wins:

1. A check in code's own message, then the form's.
2. The schema's own, and then the `message` of its [issues](https://featurevisor.com/docs/schemas/#issues) entry.
3. The application's, from `messages` on `create_schemas`.
4. The default, in English.

An issue about the value of an open object carries `key` in its params, so a message can name which. A key an open object requires is worded by its own key in `messages` and its values by `"*"`, alike when the whole value is validated and when a field's handle validates the key, and a form's messages in the same shape win over the schema's. A message function that answers no text passes to the next message. `translate` on `create_schemas` gets each issue, with the message chosen and an info that holds the context, and returns what the issue says, or `None` to keep it.

With translations, a project writes every message as text or every one as a key. `messages` then holds keys, such as `errors.required`, and `translate` turns each into text:

```python
s = create_schemas(
    f,
    messages={
        "required": "errors.required",
        "pattern": "errors.pattern",
    },
    translate=lambda issue, info: t(issue.message, issue.params, locale=info.context.get("locale")),
)
```

`t` is your translation function. The last step hands a key on unchanged, since the package fills a message's `{placeholders}` and changes nothing else. Titles and choices' titles can be keys too, which your components translate as they render them, as [Rendering forms](https://featurevisor.com/docs/use-cases/rendering-forms/#use-translation-keys) shows. An issue's `params["title"]` and `params["titles"]` hold them as written, so translate those keys before a message names them.

### Check in code

Some checks need your application, such as whether a display name is taken. Give them to a handle in `refine`, each a `Refinement` with a `key` and a `check`, and the `path` it checks, a `message` and `reads` as it needs them:

```python
from featurevisor.schemas import Refinement

async def name_available(display_name, info):
    return await names.available(display_name)

sign_up = s.get("signUp", refine=[
    Refinement("nameAvailable", name_available, path="displayName",
               message="That display name is taken"),
])

result = await sign_up.avalidate(value)
```

- `check` gets the value at its path, and `info` with the whole `input` and the `context`, and `info.read(path)` for another field. It returns `True` when the value passes, or a coroutine of it. Both values are as the rules [read them](https://featurevisor.com/docs/schemas/#read-what-people-enter), so a check never sees an empty or excluded field.
- `info.input` is the whole value on the schema's handle, and the field's own value on a field's handle, such as `sign_up.field("displayName")`. A field's handle from [`with_input`](#follow-the-values-typed-so-far) is the exception: its checks get the whole input, with the field's value in its place. A field's handle runs a check with `reads` only when every field it reads is inside that field, since the handle holds nothing else. A check of `emergencyContacts` that reads `emergencyContacts[].primary` runs on `field("emergencyContacts")`. On the handle of one row, `[]` names the other rows, so it does not. A check that reads another field runs on the schema's handle, and on a field's handle from `with_input`, which holds the whole input.
- It runs after the schema's rules, and only when nothing at or inside its path has an issue already, so a name that is too short never reaches your database.
- It passes with `True` and fails with `False`, or with `{"params": {"slug": "ada"}}`, whose params join the issue's and fill its message, such as `{slug} is taken`, and never replace `refine` or `title`.
- A check runs only for a field the value's rules have now, so none runs in a variant the context does not offer. Its params must be JSON values, or the check fails closed with `schema_check_error`. A check that reads its own field across rows, such as a unique email, makes the other rows' fields dependents.
- The checks that reach one place run in the order given, a source's lookups first, and stop at the first that fails, waiting for one that answers later before the next starts, so a typo one finds is never sent to the service the next asks. Places run side by side.
- Without a `path`, the check gets the whole value, and runs only when the value has no issue at all. `reads` names other fields whose issues hold it back too, such as `items` for a check of an order's total.
- Its issue has code `refine` and `params["refine"]` `"nameAvailable"`, with the field's title. A check that raises gives `refineError`, and validation fails closed, with a [`schema_check_error`](#when-validation-fails-closed) diagnostic that carries the exception as `originalError`. A task that is cancelled reports nothing.
- `avalidate`, `ais_valid` and `aparse` await every check, running them concurrently. The sync `validate`, `is_valid` and `parse` answer at once, so a check that is a coroutine function reports `refineError` there, and `is_valid` says `False`. Await the async ones for a handle that has such a check.

What a handle checks is fixed when it is created. The instance keeps no answers, since a server shares handles across requests. On a server, give the same key its own `check`, such as a database lookup, so its issue matches the browser's.

A check runs once for every row or value its path reaches, so a list of 1,000 rows calls it 1,000 times, and an asynchronous validation makes those calls at the same time. A check that calls a service can keep its answers by value, or limit how many calls it makes at once.

### Options from your application

Some lists only your application can answer for, such as cities for a `city` field, as [Rendering forms](https://featurevisor.com/docs/use-cases/rendering-forms/#suggest-choices-from-your-api) adds. Give a handle an `OptionSource` in `option_sources`, with a `key`, a `path`, and a `search`, a `lookup` or both:

```python
from featurevisor.schemas import OptionSource

cities = OptionSource(
    "cities",
    "city",
    reads=["country"],
    search=lambda query, info: city_index.search(info.input["country"], query),
    lookup=lambda city, info: city_index.find(info.input["country"], city),
    message="Choose a city from the list",
)

sign_up = s.get("signUp", option_sources=[cities])
city = sign_up.with_input({"country": "nl"}).field("city")

await city.search("am")
# [SchemaOption(value='Amsterdam', fields={'value': 'Amsterdam'}), SchemaOption(value='Amersfoort', fields={'value': 'Amersfoort'})]
```

- `search(query, info)` returns choices shaped like `options`, `{"value": ..., "title": ...}`, or values alone, now or as a coroutine. A handle's `search` passes it the values given to `with_input` as `info.input`, so the cities follow the country. `can_search` says whether a field has a source that searches.
- `lookup(value, info)` returns the choice for a value, `True` when it carries nothing more, or `None` when there is none. A handle's `await lookup(value)` returns the schema's own choice first, then the source's, for showing a value saved earlier.
- Validation runs `lookup` as a [check in code](#check-in-code): after the schema's rules, only for a value that is there, and not while a field `reads` names has an issue. A field's handle from `with_input`, such as `sign_up.with_input(values).field("city")`, runs it with the whole input, so a field checked as the user types is looked up too. A value it cannot find has code `enum` and `params["optionSource"]` `"cities"`, worded by `message`, and otherwise `Value at "city" is not one of its choices.` A lookup that raises gives `refineError` and `schema_check_error`, as a check does.
- A handle with a `lookup` needs `avalidate`. Sources that only search change nothing, and suit a field that takes any text but suggests some.

A field whose schema lists its own choices validates against them first, so a lookup only sees a value they allow. On a server, give the same key a `lookup` against your database, so its issue matches the browser's.

### Read form data

A form posted to a server arrives as text. Validation never coerces, so read it by the schema's types first. `from_form_data` takes any of three shapes: the native form data of your web framework, a raw `application/x-www-form-urlencoded` body as text or bytes, and an ordered list of name and value pairs. Anything else raises a `TypeError` that says what it takes.

```python
value = sign_up.from_form_data(request_form)  # Django's QueryDict, werkzeug's or Starlette's form data
value = sign_up.from_form_data(body)  # the raw body, as text or bytes
value = sign_up.from_form_data(parse_qsl(body, keep_blank_values=True))  # pairs, in the order posted

result = sign_up.validate(value)
```

A mapping of names to lists, which `urllib.parse.parse_qs` gives, goes in too. A raw body is decoded as a browser's `URLSearchParams` does: a plus is a space, an escape that is not two hex digits stays as written, bytes that are not UTF-8 read as U+FFFD, and an empty piece names no field. Keep blank values when you parse it yourself, since a name sent empty is how a form clears a field. With `body` of `email=user-1%40example.com&displayName=+Ada+&accountType=business&taxId=&invites.0.name=Bo&invites.1.name=&submit=Save`, the value is:

```python
{
    "email": "user-1@example.com",
    "displayName": " Ada ",
    "accountType": "business",
    "invites": [{"name": "Bo", "admin": False}, {"admin": False}],
}
```

| Form data                                                    | Value                                                                  |
| ------------------------------------------------------------ | ---------------------------------------------------------------------- |
| Names such as `address.city` or `items.0.name`               | Nested dictionaries and lists                                          |
| A name given several times, or `tags[]`                      | A list, for a list field                                               |
| An empty string                                              | Missing, or `None` for a nullable field that is no list                |
| An `integer` field                                           | The number its text spells with a sign and digits, or the text         |
| A `number` field                                             | The decimal its text spells, with a point and an exponent, or the text |
| `55.000` or `1e3` in an `integer` field                      | The text, which the field's type refuses                               |
| A name with a `__proto__`, `prototype` or `constructor` step | Left out                                                               |
| `labels["member.joined"]`                                    | One key, as `field` takes it                                           |
| A number too large to hold, such as an ID                    | The text, which the field's type refuses                               |
| `on` or `true` in a `boolean` field                          | `True`                                                                 |
| `false`, or a box left unchecked                             | `False`, as a checkbox sends nothing                                   |
| A name the schema does not describe                          | Left out, such as a submit button's                                    |
| A required list with nothing chosen                          | `[]`, as a multiple select sends nothing                               |
| A row of objects with every input empty                      | `{}`, so later rows keep their indices                                 |
| A list's rows, whatever their indexes                        | Read in index order and numbered from 0                                |
| An empty item of a list of values named by its index         | An empty string, which keeps its place                                 |
| A file                                                       | Left as it is                                                          |

Unchecked boxes and empty required lists read this way at every depth, inside a required object no input names too. An optional object no input names stays absent, whatever it requires, as a form that never opened it leaves it. So a form that sends nothing for the `notifications` of [Rendering forms](https://featurevisor.com/docs/use-cases/rendering-forms/#add-a-group-and-a-list) has no `notifications`, and one that ticks a box in it reads the other as `False`. Text a field cannot take, such as `yes` for a boolean, stays text, and validation reports its `type`. Each row and each open value is read under the mutations its own value brings, and a field name that variants share is read by the variant the value chooses, so `0042` stays text for a bank and is 42 for a card. An all empty row of nullable objects is kept, an optional object nothing was posted for is absent, the keys of an object that allows any value are read as text, and only a box reads a missing answer as `False`, while an `enum: [True, False]` question stays missing. An empty file a form posts, with no name and size 0, reads as an empty text. A list's rows come in index order and are numbered from 0, so a form that removed a row reads the rest in order, and a far index such as `invites.5000.email` is one row. Rows that `[]` or a name given again add come after them, in the order posted. Every row posted stays, so rows are never more than the names posted. `from_form_data(data, context)` reads under the mutations that match in the context, and where the schema has mutations it reads again under a view of what it read, starting from the handle's own place with no input, until a reading comes back that was seen before, at most ten times, so the fields a mutation brings, such as a variant it appends, are read too.

### Validate on the server

`parse` answers a request with a value or a `SchemaError`, as [Validate a value](#validate-a-value) shows. A form posted to the server is text, so a handler [reads it by the schema's types](#read-form-data) first, then validates what it read. `parse` returns what was checked, without any field the schema leaves out, whatever the request sent.

A rule changed in your project reaches the browser and the server at their next datafile, so the two never disagree. A schema whose conditions read who is asking, such as `longerNames` reading `plan`, needs the request's context, so pass it as the third argument of `parse`:

```python
@app.post("/sign-up")
def sign_up_endpoint(body: dict, user: User):
    try:
        value = s.parse("signUp", body, {"plan": user.plan})
    except SchemaError as error:
        raise HTTPException(status_code=400, detail=error.flattened.to_dict())

    return create_account(value)
```

A result serializes as Standard Schema's shape too, so `result.to_dict()` is what a handler sends where it wants the issues and no exception.

JavaScript also has `formAction`, which answers a form posted to a server action, and generated types per schema. Neither has a counterpart in this SDK.

### Listen for changes

`subscribe` calls back when the handle's [`version`](#validate-again-at-the-right-time) changes, and returns a function that stops it. A new datafile that changes the schema counts, and so does a change to a schema it references, to a segment, flag or global variable its conditions read, or to the context or the sticky values its rules read:

```python
country = s.get("signUp").field("country")

stop = country.subscribe(lambda: render_choices(country.options))
```

A datafile or a context that changes none of these, such as a locale nothing reads, calls nothing. `s.close()`, or leaving a `with create_schemas(f) as s:` block, stops every listener the instance started and removes its module from the Featurevisor instance.

### Values in other shapes

A value can be dictionaries, lists, strings, numbers, booleans and `None`, or a dataclass, a pydantic model, a tuple or another mapping or sequence, converted first. A `bool` is never a number, although Python makes it an `int`. Numbers follow JavaScript's doubles:

| Python value                | Result                                                      | What to pass                                                 |
| --------------------------- | ----------------------------------------------------------- | ------------------------------------------------------------ |
| An `int` or a `float`       | A `number`, an `int` too big for a double reads as infinity | The value itself, read JSON with `parse_float=float`         |
| A `Decimal` or a `Fraction` | A `type` issue that names it `decimal` or `fraction`        | `float(value)`, or text with a `pattern` if it must be exact |

A message prints a number as JavaScript does, so `9007199254740993` is `9007199254740992`. Give Django's `DecimalField` values to the schema as `float(value)` or as text.

### Patterns

Schema patterns are JavaScript regular expressions with the `u` flag, and they mean the same here: `$` is the end of the value, `\s` is JavaScript's whitespace, and `.` reads an emoji as one character, as lengths do. A pattern that does not compile with `u`, such as `[a-z\_]`, fails every value with one `schema_pattern_unsupported` diagnostic.

`format` reads `date`, `date-time` and `semver`, and any other shape of text, such as an email address, is a project's own `pattern`.

### When validation fails closed

A rule that cannot be applied fails the values it applies to with a `refineError` issue, and says why in a diagnostic, so nothing passes that was never checked. A schemas instance reports through the same [diagnostics](#diagnostics), so a schema that fails values closed shows up where flags' errors do:

| Code                         | Reported when                                                                                                                                                                                                                     |
| ---------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `schema_not_found`           | A key the datafile does not have is validated, at `warn`                                                                                                                                                                          |
| `schema_pattern_unsupported` | A pattern does not compile                                                                                                                                                                                                        |
| `schema_mutation_error`      | A mutation cannot be applied, or an operation of it reaches nothing, with the error in `originalError`                                                                                                                            |
| `schema_reference_depth`     | A value nests a schema's references to itself more than 128 deep                                                                                                                                                                  |
| `schema_check_error`         | A [check in code](#check-in-code) or a lookup fails, with its error                                                                                                                                                               |
| `schema_read_missing`        | A [limit read from elsewhere](https://featurevisor.com/docs/schemas/mutations/#read-limits-from-elsewhere) has no value, and no `ifMissing`                                                                                       |
| `schema_read_invalid`        | A limit reads a value it cannot use, such as text for a `maximum`                                                                                                                                                                 |
| `schema_keyword_unsupported` | The schema has a rule or a `format` this release of the package does not know, or a mutation's or an issue entry's conditions hold a construct this SDK does not read, under `keyword` `conditions` with the `construct` in words |
| `schema_read_skipped`        | `ifMissing: skip` let a value pass without its limit, at `debug`                                                                                                                                                                  |

Each but the last fails the value closed, with the issue [Read the issues](#read-the-issues) lists for it. They are reported once until the next datafile, for each schema and what went wrong in it. `schema_read_skipped` is reported every time, so telemetry can count what passed without its limit. `schema_pattern_unsupported` holds only the `pattern` and is reported once for each pattern.

A request cannot make validation do unbounded work. A schema follows at most 128 references inside one another, so a tree whose nodes each reference the tree's schema can be 128 levels deep, and the node at the 129th fails closed. A field path of more than 256 steps is validated alone and has no dependents. A form name has at most 256 steps, and an index in it must be below the number of entries. A field path in a view that names a row more than 1,024 past the end of a list is validated alone. A handle keeps at most 1,024 field handles, and an instance remembers at most 1,024 reports of missing keys.

## Close

`close()` removes event listeners and closes modules, on the instance and on a child:

```python
f.close()
```

## OpenFeature

The provider targets OpenFeature specification `0.8.0` through OpenFeature Python SDK `0.10.x`, tested with `0.10.0`. OpenFeature remains optional and is not installed or imported by the base Featurevisor package.

### Installation

```bash
pip install "featurevisor[openfeature]>=4.0.0,<5"
```

If the extra is not installed, importing `featurevisor.openfeature` reports the installation command needed to enable it.

### Provider setup

```python
from featurevisor.openfeature import FeaturevisorOpenFeatureProvider
from openfeature import api
from openfeature.evaluation_context import EvaluationContext

provider = FeaturevisorOpenFeatureProvider({"datafile": datafile_content})
api.set_provider_and_wait(provider)

client = api.get_client()
enabled = client.get_boolean_value(
    "checkout",
    False,
    EvaluationContext(targeting_key="user-4", attributes={"country": "nl"}),
)
```

Call `api.shutdown()` during application shutdown. This closes a Featurevisor instance created by the provider and releases provider subscriptions.

### Flag key mapping

| OpenFeature key         | Featurevisor evaluation          |
| ----------------------- | -------------------------------- |
| `checkout`              | Boolean flag for `checkout`      |
| `checkout:variation`    | Variation value for `checkout`   |
| `buyButton:label`       | Variable `label` for `buyButton` |
| `variable:supportEmail` | Global variable `supportEmail`   |

Boolean variables use the boolean resolver. Integer and double variables use their matching numeric resolvers. Arrays, objects, and JSON variables use the object resolver.

The first separator divides the feature key from the selector. Use `key_separator` and `variation_key` when project keys require a different grammar:

```python
provider = FeaturevisorOpenFeatureProvider(
    {"datafile": datafile_content},
    key_separator="/",
    variation_key="$variation",
    global_variable_prefix="$variable",
)
```

This makes `checkout/$variation` the variation key, `buyButton/label` a feature variable key, and `$variable/supportEmail` a global variable key. The global prefix defaults to `variable` and cannot contain the separator.

### Context mapping

OpenFeature's targeting key maps to `userId` by default. Use `targeting_key_field` to map it to another Featurevisor context field:

```python
provider = FeaturevisorOpenFeatureProvider(
    {"datafile": datafile_content},
    targeting_key_field="accountId",
)
```

The provider distinguishes a missing targeting key from an explicitly empty one when called directly. The upstream OpenFeature Python client merges contexts with a truthy fallback, so it drops an empty targeting key before the provider receives it. To override an existing targeting field with an empty string through that client, set the configured field itself in `attributes`, such as `{"userId": ""}`. Clear any inherited nonempty targeting key at its source first, since it would overwrite that attribute again. A narrower empty key may not clear it.

OpenFeature context attributes are copied without mutating the incoming context. Nested arrays and mappings are preserved. Datetimes are normalized to UTC ISO strings, matching the JavaScript provider.

### Resolution details

The provider maps Featurevisor evaluation results to OpenFeature details:

| Featurevisor result                                            | OpenFeature result            |
| -------------------------------------------------------------- | ----------------------------- |
| Forced, sticky, rule match or composed variable                | `TARGETING_MATCH`             |
| Traffic allocation                                             | `SPLIT`                       |
| Unmet root conditions, disabled variation or disabled variable | `DISABLED`                    |
| No match or variable default                                   | `DEFAULT`                     |
| Missing feature, variable, or variations                       | `ERROR` with `FLAG_NOT_FOUND` |
| Wrong resolver type                                            | `ERROR` with `TYPE_MISMATCH`  |
| Invalid datafile                                               | `ERROR` with `PARSE_ERROR`    |
| Evaluation failure                                             | `ERROR` with `GENERAL`        |

Errors return the default value supplied to OpenFeature. A malformed datafile uses the stable message `Could not parse datafile`. A later successful `set_datafile` call clears the parse error.

Resolution metadata can include `featureKey`, `variableKey`, `featurevisorReason`, `revision`, `schemaVersion`, `ruleKey`, `bucketKey`, `bucketValue`, `forceIndex`, `variableOverrideIndex`, and `variableOverrideKey`. The selected variation is exposed as the OpenFeature variant when available.

### Tracking

Tracking is a no-op unless `on_track` is configured:

```python
def handle_track(name, context, details):
    print(name, context, details)

provider = FeaturevisorOpenFeatureProvider(
    {"datafile": datafile_content},
    on_track=handle_track,
)
```

### Using an existing Featurevisor instance

```python
from featurevisor import create_featurevisor

featurevisor = create_featurevisor({"datafile": datafile_content})
provider = FeaturevisorOpenFeatureProvider(featurevisor=featurevisor)
```

The caller owns an instance passed this way. Provider shutdown does not close it. Call `featurevisor.close()` when every consumer is finished with it. When the provider creates the instance from options, the provider owns and closes it. If both are supplied, `featurevisor` takes precedence over the options dictionary.

An invalid initial datafile in an owned instance fails `set_provider_and_wait` with `ParseError`, independently of `logLevel`. A valid datafile update clears the error and emits readiness. Supplied diagnostic callbacks keep their normal filtering. Shutdown removes provider subscriptions and closes only an owned instance.

See the [OpenFeature provider guide](https://featurevisor.com/docs/sdks/openfeature/) for resolution reasons, errors, metadata, tracking, lifecycle, and providers for other languages.

## CLI usage

Install the package in your Python environment:

```bash
python -m pip install "featurevisor>=4.0.0,<5"
```

The native test runner requires Node.js 24 or later. Install the Node.js CLI in your Featurevisor project:

```bash
npm install --save-dev @featurevisor/cli@^4.0.0
```

The native CLI provides `test`, `benchmark` and `assess-distribution`. Use the Node.js CLI for authoring commands such as `init`, `lint` and `build`. Native commands delegate project parsing, test listing, matrix expansion and datafile generation to `npx featurevisor`, then evaluate with this Python SDK. The SDK runtime has no Node.js dependency.

Options use kebab case, such as `--project-directory-path`. The camelCase forms from earlier releases still work, and `--root-directory-path` is an alias for `--project-directory-path`. Pass values as `--name=value` or `--name value`. Repeat `--target` to select several targets in order. Run `<command> --help` to list every option.

Duplicate targets are evaluated once, at their first position. `--n` and `-n` accept a positive integer.

### Test

```bash
python -m featurevisor test \
  --project-directory-path=/path/to/featurevisor-project \
  --only-failures
```

See [Testing](https://featurevisor.com/docs/testing/) for authoring specs and [Checks](https://featurevisor.com/docs/testing/#checks) for check syntax and operators.

Useful test options:

- `--key-pattern=<pattern>` and `--assertion-pattern=<pattern>` filter tests.
- A schema spec can expect the fields a view leaves out with `expectedExcluded`, a list of paths such as `[guests, 0, passportNumber]` compared in any order, and a list's `minItems` and `maxItems` in `expectedConstraints`. `list --tests` lists a spec lint refuses with its refusals, and the runner fails each of its cases with the refusals under that case's own assertion and the spec's own, and runs the rest.
- `--entity-type=scenario` selects scenarios, and `--entity-type=schema` schema specs, which validate their values with `featurevisor.schemas` as the JavaScript CLI does. `--set=<set>` selects one project set. Omitting `--set` runs all sets.
- `--case=<id>` reruns one expanded case. Copy the opaque ID or rerun command from a failure report.
- `--json --pretty` produces an indented JSON report.
- `--coverage` reports observed rule and override selections. `--uncovered` lists features and global variables without associated specs.
- `--only-failures`, `--quiet`, `--verbose` and `--show-datafile` control diagnostic output.

### Benchmark

The examples below use a project without environments. Add `--environment=<name>` if your project configures environments. In a sets project, omit `--set` to run every set or pass `--set=<name>`. Repeat `--target=<key>` to evaluate specific target datafiles. The Node.js CLI validates these options and builds the datafiles. Python evaluates them. Replace `checkout` with a feature defined in your project.

```bash
python -m featurevisor benchmark \
  --project-directory-path=/path/to/featurevisor-project \
  --feature=checkout \
  --context='{"country":"nl"}' \
  --n=1000
```

Use `--variation` for a variation or `--variable=<key>` for a feature variable. Omit `--feature` to benchmark a global variable. Do not combine `--variation` with `--variable`. See [Benchmarking](https://featurevisor.com/docs/cli/#benchmarking).

### Assess distribution

```bash
python -m featurevisor assess-distribution \
  --project-directory-path=/path/to/featurevisor-project \
  --feature=checkout \
  --populate-uuid=userId \
  --n=1000
```

Repeat `--populate-uuid=<key>` to generate UUID values for multiple context attributes. Supply one key per option. See [Assess distribution](https://featurevisor.com/docs/cli/#assess-distribution).

## GitHub repositories

- SDK: [featurevisor/featurevisor-python](https://github.com/featurevisor/featurevisor-python)
- Example application: [featurevisor/featurevisor-example-python](https://github.com/featurevisor/featurevisor-example-python)

<!-- FEATUREVISOR_DOCS_END -->

<a id="getting-evaluation-snapshots"></a>
<a id="getting-evaluations"></a>

The aggregate evaluation reference has moved to [Evaluate everything at once](#evaluate-everything-at-once).

<a id="sticky-features-and-variables"></a>
<a id="sticky"></a>

The sticky state reference has moved to [Sticky values](#sticky-values).

## Development

This repository assumes:

- Python 3.10+
- Node.js with `npx`
- Access to a Featurevisor project for CLI and tester integration

Run the local test suite:

```bash
python -m pip install -e '.[dev]'
make check
```

`make check` runs the base SDK tests, OpenFeature provider tests, and static type checking. Run them separately with `make test`, `make test-openfeature`, and `make typecheck`.

Run `PYTHONPATH=src python3 -m unittest discover -s tests -p test_readme_initialization.py -v` to run the README's "Create an instance" snippet with simulated HTTP responses. The check covers evaluation, cleanup and failures without network access, and also runs in the ordinary SDK suite and CI.

Run the example project integration directly:

```bash
PYTHONPATH=src python3 -m featurevisor test \
  --projectDirectoryPath=../featurevisor/examples/example-1 \
  --onlyFailures
```

Or use:

```bash
make test-example-1
```

## Releasing

The next release is `4.3.0`, with the evaluation contract: every evaluation observed, a `key` on each, and package evaluations that answer through every module phase. A failed variation or variable now returns the call's default whatever failed, a module's `beforeEvaluation` or `afterEvaluation`, the evaluation or its dependencies, a global variable's included, and the detailed evaluation carries it with reason `error`. Before, only a failure while evaluating returned the default, and the others returned `None`. It includes the optional OpenFeature extra and the schemas subpackage. Before tagging, run `make check`, build both distributions with `python -m build`, and validate them with `python -m twine check dist/*`. Verify a base wheel installation without OpenFeature and a separate installation with the extra. The publish workflow rejects a tag that does not match `pyproject.toml`.

- Update version in pyproject.toml
- Push commit to main branch
- Wait for CI to complete
- Tag the release with the version number `vX.X.X`
- This will trigger a new release to PyPI

Each release's notes are in [RELEASE_NOTES.md](RELEASE_NOTES.md).

## License

MIT © [Fahad Heylaal](https://fahad19.com)
