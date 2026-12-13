"""OpenLineage: a result as the data-quality assertions dataset facet.

::

    from akad.integrations.openlineage import FACET_KEY, to_openlineage_facet

    facet = to_openlineage_facet(result)
    # attach to the input dataset of your run event:
    # {"namespace": ..., "name": ..., "inputFacets": {FACET_KEY: facet}}

:func:`to_openlineage_facet` builds the facet as plain JSON data, following
the OpenLineage ``DataQualityAssertionsDatasetFacet`` spec (version 1-0-1),
and needs no OpenLineage package. With ``akad-framework[openlineage]``
(the ``openlineage-python`` client), :func:`to_openlineage_facet_object`
returns the client's facet object instead, ready for its ``InputDataset``.

Each clause that ran becomes one assertion: ``assertion`` is the clause type
(with the rule name for rules, ``business_rule(positive_amount)``),
``success`` is true only for ``PASS``, and ``column`` is set for schema and
quality clauses, whose target is a column. ``SKIPPED`` clauses did not run
and are left out. The facet carries no data values, so it needs no
redaction.
"""
from __future__ import annotations

from typing import Any

from akad import __version__
from akad.integrations._common import clause_name
from akad.integrations._optional import import_optional
from akad.models.result import ClauseResult, ClauseStatus, ValidationResult

#: Key of the facet in a dataset's ``inputFacets``.
FACET_KEY = "dataQualityAssertions"
SCHEMA_URL = (
    "https://openlineage.io/spec/facets/1-0-1/DataQualityAssertionsDatasetFacet.json"
    "#/$defs/DataQualityAssertionsDatasetFacet"
)
PRODUCER = f"https://github.com/FaizalAzman/Akad/tree/v{__version__}"

# Clause types whose target is a column of the dataset.
_COLUMN_PREFIXES = ("schema.", "quality")


def _assertion(clause: ClauseResult) -> dict[str, Any]:
    on_column = clause.clause_target is not None and clause.clause_type.startswith(_COLUMN_PREFIXES)
    entry: dict[str, Any] = {
        "assertion": clause.clause_type if on_column else clause_name(clause),
        "success": clause.status == ClauseStatus.PASS,
    }
    if on_column:
        entry["column"] = clause.clause_target
    return entry


def assertions(result: ValidationResult) -> list[dict[str, Any]]:
    """The facet's ``assertions`` list: one entry per clause that ran."""
    return [_assertion(c) for c in result.clause_results if c.status != ClauseStatus.SKIPPED]


def to_openlineage_facet(result: ValidationResult, *, producer: str = PRODUCER) -> dict[str, Any]:
    """*result* as a ``DataQualityAssertionsDatasetFacet`` dict
    (``_producer``, ``_schemaURL``, ``assertions``), to put under
    :data:`FACET_KEY` in an input dataset's ``inputFacets``."""
    return {"_producer": producer, "_schemaURL": SCHEMA_URL, "assertions": assertions(result)}


def to_openlineage_facet_object(result: ValidationResult) -> Any:
    """*result* as the ``openlineage-python`` client's
    ``DataQualityAssertionsDatasetFacet`` (``openlineage.client.facet_v2``).

    Needs ``pip install "akad-framework[openlineage]"``; raises
    :class:`ImportError` saying so when the client is missing. The client
    sets ``_producer`` and ``_schemaURL`` itself.
    """
    module = import_optional(
        "openlineage.client.generated.data_quality_assertions_dataset",
        feature="to_openlineage_facet_object()",
        install='Install the OpenLineage client: pip install "akad-framework[openlineage]" '
        "(to_openlineage_facet() needs no extra).",
    )
    return module.DataQualityAssertionsDatasetFacet(
        assertions=[module.Assertion(**entry) for entry in assertions(result)],
    )
