import pandera.pandas as pa

TABLE = "restructuring"

SCHEMA = pa.DataFrameSchema(
    checks=[pa.Check(
        lambda df: ~((df.grade_after < df.grade_before) & df.upgrade_evidence_ref.isna())
    )],
    strict=False,
)
