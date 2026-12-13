"""Akad's pytest plugin, registered through the ``pytest11`` entry point.

It adds one fixture, ``akad_assert_contract``, and nothing else: no hooks, no
options, no markers, so installing Akad changes no other pytest run. The
module is top-level, outside the ``akad`` package, and imports Akad only when
a test asks for the fixture, so test runs that never use it do not pay for
importing Akad (pandas, PyArrow, pydantic) and see none of its import-time
warnings.

The same function is importable without the plugin::

    from akad.testing import assert_contract
"""
from __future__ import annotations

from typing import Any

import pytest


@pytest.fixture
def akad_assert_contract() -> Any:
    """:func:`akad.testing.assert_contract`: check a frame against a contract
    and fail the test with the failing clauses listed::

        def test_orders(akad_assert_contract):
            akad_assert_contract(orders_df, "contracts/orders.yaml")
    """
    from akad.testing import assert_contract

    return assert_contract
