import great_expectations.expectations as gxe
from great_expectations.expectations.row_conditions import Column

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.ExpectColumnValuesToBeInSet(
        column="stage", value_set=[3],
        row_condition=((Column("dpd") > 90) & (Column("default_override_flag") == False))
        | ((Column("dpd") > 90) & Column("default_override_flag").is_null())),
    gxe.ExpectColumnValuesToNotBeNull(
        column="stage",
        row_condition=((Column("dpd") > 90) & (Column("default_override_flag") == False))
        | ((Column("dpd") > 90) & Column("default_override_flag").is_null())),
]
