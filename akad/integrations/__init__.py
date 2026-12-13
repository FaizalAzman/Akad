"""Optional adapters between Akad and other tools.

Each module imports its tool only when the module itself is imported, so
``import akad`` never loads any of them:

- :mod:`akad.integrations.airflow`: ``AkadValidateOperator``, a task that
  validates a contract (needs Apache Airflow, installed by you);
- :mod:`akad.integrations.dagster`: ``akad_asset_check``, an asset check
  factory (needs Dagster, installed by you);
- :mod:`akad.integrations.openlineage`: the data-quality assertions dataset
  facet of a result (plain dict without extras; the client's facet object
  with ``akad-framework[openlineage]``);
- :mod:`akad.integrations.otel`: OpenTelemetry spans per run, with an event
  per clause (``akad-framework[otel]``).

The pytest helper lives in :mod:`akad.testing` (``assert_contract``), and the
pytest plugin that offers it as a fixture is registered when Akad is installed.
"""
