`hoglint compare --base HEAD^1` exited 2. It fails this check on the rows under **From this PR: blocks**.

**From this PR: blocks**

hoglint blocks the rows in this section.

```text
a package with no row of the rule takes its first (fails) (1)
  visual_review had no public-surface row at the base; this change adds products/visual_review/backend/logic/ci_probe.py:3 (products.event_definitions.backend.models.event_definition.EventDefinition)
code growth (fails) (2)
  contracts-no-django products.visual_review.backend.facade.contracts: 0 -> 1
  model-crossings products.event_definitions.backend.models.event_definition.EventDefinition in-collection visual_review: 0 -> 1
```

Rows on the lines this PR changes:

```text
contracts-no-django: products.visual_review.backend.facade.contracts reaches django.db.models: products.visual_review.backend.facade.contracts -> django.db.models
  at products/visual_review/backend/facade/contracts.py:21  [team-devex]
  why: A contracts module must import without Django. Other products and tools import contracts where Django is not set up.
  fix (needs care): Break the chain at its first step. Move that import into the function that uses it, or under TYPE_CHECKING if only a type needs it.
  fix (needs care): Move the code that needs Django out of the contracts module.
  see: hoglint explain contracts-no-django
model-crossings: products.visual_review.backend.logic.ci_probe uses products.event_definitions.backend.models.event_definition.EventDefinition in the shape in-collection, which the rule does not allow
  at products/visual_review/backend/logic/ci_probe.py:7  [team-devex]
  why: Outside its product, a model may appear only as a type, a cast, value rows, a signal sender or in the team-extension registry. A query or a write from outside the product depends on the tables of that product.
  fix (needs care): If the code reads a few values, call a facade function that returns them as values or as a contract type.
  fix (needs care): If the code changes the record, call a facade function that makes the change. Pass the id.
  needs a person: If no facade function fits, stop and tell the person. The owners of the product decide what its facade offers.
  see: hoglint explain model-crossings
dynamic-imports [introduced, not-modelled] products/visual_review/backend/logic/ci_probe.py:7: dynamic-import '' did not resolve
  why: This commit adds code that hoglint cannot judge, so the commit cannot pass.
  fix (safe): If the set of names is fixed, write each name out.
  needs a person: If the code must compute the name, stop and tell the person. The config declares such patterns.
  see: hoglint explain dynamic-imports
```

**From this PR: reports only**

These rows never block.

```text
findings new (1)
  public-surface products.event_definitions.backend.models.event_definition.EventDefinition products.visual_review.backend.logic.ci_probe import
```

Rows on the lines this PR changes:

```text
public-surface: products.visual_review.backend.logic.ci_probe names products.event_definitions.backend.models.event_definition.EventDefinition, which is not exported to it
  at products/visual_review/backend/logic/ci_probe.py:3  [team-devex]
  fix (safe): If the facade of the product exports the same object, import it from the facade.
  fix (needs care): If the code belongs to the product, move it into the product.
  needs a person: If the facade must export a new name, stop and tell the person. The owners of the product decide what its facade exports.
  fix (needs care): For a patch target in a test: patch the name in the module of your own package that looks it up, or test through the product's facade instead of patching its internals.
```

**From this PR: for a person's review**

These rows do not block by themselves.

```text
ledger lines added (21)
  model-registrations products.actions.backend.models.action.Action posthog.api.file_system.deletion registered  1
  model-registrations products.actions.backend.models.action.Action posthog.models.resource_transfer.registered_models registered  1
  model-registrations products.canvas.backend.models.Canvas posthog.api.file_system.deletion registered  1
  model-registrations products.cdp.backend.models.hog_functions.hog_function.HogFunction posthog.api.file_system.deletion registered  1
  model-registrations products.cohorts.backend.models.cohort.Cohort posthog.api.file_system.deletion registered  1
  model-registrations products.dashboards.backend.models.dashboard.Dashboard posthog.api.file_system.deletion registered  1
  model-registrations products.dashboards.backend.models.dashboard.Dashboard posthog.models.resource_transfer.registered_models registered  1
  model-registrations products.dashboards.backend.models.dashboard_tile.DashboardTile posthog.models.resource_transfer.registered_models registered  1
  model-registrations products.dashboards.backend.models.dashboard_tile.Text posthog.models.resource_transfer.registered_models registered  1
  model-registrations products.dashboards.backend.models.dashboard_widget.DashboardWidget posthog.models.resource_transfer.registered_models registered  1
  model-registrations products.early_access_features.backend.models.EarlyAccessFeature posthog.api.file_system.deletion registered  1
  model-registrations products.experiments.backend.models.experiment.Experiment posthog.api.file_system.deletion registered  1
  model-registrations products.experiments.backend.models.experiment.Experiment posthog.models.resource_transfer.registered_models registered  1
  model-registrations products.experiments.backend.models.experiment.ExperimentHoldout posthog.models.resource_transfer.registered_models registered  1
  model-registrations products.experiments.backend.models.experiment.ExperimentSavedMetric posthog.models.resource_transfer.registered_models registered  1
  model-registrations products.experiments.backend.models.experiment.ExperimentToSavedMetric posthog.models.resource_transfer.registered_models registered  1
  model-registrations products.feature_flags.backend.models.feature_flag.FeatureFlag posthog.api.file_system.deletion registered  1
  model-registrations products.notebooks.backend.models.Notebook posthog.api.file_system.deletion registered  1
  model-registrations products.product_analytics.backend.models.insight.Insight posthog.api.file_system.deletion registered  1
  model-registrations products.session_replay.backend.models.session_recording_playlist.SessionRecordingPlaylist posthog.api.file_system.deletion registered  1
  model-registrations products.surveys.backend.models.Survey posthog.api.file_system.deletion registered  1
new group edges (pair, kind, context) (2)
  visual_review event_definitions import prod
  visual_review event_definitions reference function_local+prod
new or changed limit sites: the reading does not follow them (a person's review; never blocks) (1)
  limit-9 products/visual_review/backend/logic/ci_probe.py:7 in load: `a computed module` handed on: a module value computed from a name, handed on in a function body: what the recipient does with it is not followed
policy entries changed (7)
  relax    changed  django.hooks  (29 findings disappear)
  tighten  removed  exception {"match": {"dst.symbol": "products.session_replay.backend.models.session_recording_playlist.SessionRecordingPlaylist", "edge.label": "registered", "src.module": "posthog.models.file_system.unfiled_file_saver"}, "owners": ["team-replay"], "reason": "Session replay registers its playlist model with the file system's unfiled saver from ReplayConfig.ready, as actions, canvas, dashboards and experiments do, so core never imports it. The row is new only because the model moved out of core. Exit: the file system takes a facade-level registration instead of a model.", "review_by": "2027-03-01", "rule": "model-crossings", "scope": "prod"}  (exception removed)
  neutral  changed  rules.core-internals  (no effect on base or head code)
  neutral  changed  rules.facade-bypass  (no effect on base or head code)
  relax    changed  rules.model-crossings  (14 findings disappear)
  tighten  added    rules.model-registrations  (21 findings appear)
  relax    changed  rules.public-surface  (15 findings disappear)
debt the new scanner, policy or environment no longer sees (review) (11)
  model-crossings products.actions.backend.models.action.Action registered core: 2 -> 0  [scanner+policy]
  model-crossings products.canvas.backend.models.Canvas registered core: 1 -> 0  [scanner+policy]
  model-crossings products.dashboards.backend.models.dashboard.Dashboard registered core: 2 -> 0  [scanner+policy]
  model-crossings products.dashboards.backend.models.dashboard_tile.DashboardTile registered core: 1 -> 0  [scanner+policy]
  model-crossings products.dashboards.backend.models.dashboard_tile.Text registered core: 1 -> 0  [scanner+policy]
  model-crossings products.dashboards.backend.models.dashboard_widget.DashboardWidget registered core: 1 -> 0  [scanner+policy]
  model-crossings products.experiments.backend.models.experiment.Experiment registered core: 2 -> 0  [scanner+policy]
  model-crossings products.experiments.backend.models.experiment.ExperimentHoldout registered core: 1 -> 0  [scanner+policy]
  model-crossings products.experiments.backend.models.experiment.ExperimentSavedMetric registered core: 1 -> 0  [scanner+policy]
  model-crossings products.experiments.backend.models.experiment.ExperimentToSavedMetric registered core: 1 -> 0  [scanner+policy]
  model-crossings products.feature_flags.backend.models.team_feature_flags_config.TeamFeatureFlagsConfig registered core: 1 -> 0  [scanner+policy]
```

**Not on lines this PR changes**

- None.

Advisory rows, which never block: 4864.
