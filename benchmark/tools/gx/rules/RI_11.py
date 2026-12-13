import great_expectations.expectations as gxe
from great_expectations.expectations.row_conditions import Column

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.ExpectColumnValuesToBeBetween(
        column="stage", min_value=2,
        row_condition=((Column("dpd") > 30) & (Column("sicr_override_flag") == False))
        | ((Column("dpd") > 30) & Column("sicr_override_flag").is_null())),
    gxe.ExpectColumnValuesToNotBeNull(
        column="stage",
        row_condition=((Column("dpd") > 30) & (Column("sicr_override_flag") == False))
        | ((Column("dpd") > 30) & Column("sicr_override_flag").is_null())),
]
