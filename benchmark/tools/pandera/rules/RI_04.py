import pandera.pandas as pa

TABLE = "snapshot"

SCHEMA = pa.DataFrameSchema({"rr_flag": pa.Column(nullable=False)}, strict=False)
