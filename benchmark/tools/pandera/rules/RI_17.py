import pandera.pandas as pa

TABLE = "restructuring"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(lambda df: ~(df.kind.eq("restructure") & df.new_selling_price.isna()))],
    strict=False,
)
