from __future__ import annotations

from abc import ABC, abstractmethod

import pandas as pd
import pyarrow as pa

from akad.errors import AkadError
from akad.models.contract import DatasetSpec

# Arrow types whose NumPy conversion loses information: an integer column with
# a null becomes float64 (int64 values above 2**53 then collide), and a boolean
# column with a null becomes an object column of Python values. These map to
# pandas' nullable extension dtypes instead, whether or not the column holds a
# null, so a column's dtype does not depend on the data in this batch. Other
# types (floats, strings, timestamps, decimals, dates, lists, structs) keep
# pyarrow's default conversion.
_NULLABLE_DTYPES: dict[pa.DataType, object] = {
    pa.int8(): pd.Int8Dtype(),
    pa.int16(): pd.Int16Dtype(),
    pa.int32(): pd.Int32Dtype(),
    pa.int64(): pd.Int64Dtype(),
    pa.uint8(): pd.UInt8Dtype(),
    pa.uint16(): pd.UInt16Dtype(),
    pa.uint32(): pd.UInt32Dtype(),
    pa.uint64(): pd.UInt64Dtype(),
    pa.bool_(): pd.BooleanDtype(),
}


def arrow_to_pandas(table: pa.Table) -> pd.DataFrame:
    """Convert an Arrow table to pandas without turning integers into floats.

    Integer and boolean columns become pandas nullable dtypes (``Int64``,
    ``boolean``, ...); everything else converts as ``Table.to_pandas()`` does.
    """
    return table.to_pandas(types_mapper=_NULLABLE_DTYPES.get)


class DataReadError(AkadError):
    """Raised when a DataReader cannot load the requested dataset."""


class DataReader(ABC):
    @abstractmethod
    def read(self, spec: DatasetSpec) -> pd.DataFrame:
        """Read the dataset and return a DataFrame. Raise DataReadError on failure."""
        ...

    @abstractmethod
    def get_last_modified(self, spec: DatasetSpec) -> float:
        """Return Unix epoch of last modification. Raise NotImplementedError if unsupported."""
        ...
