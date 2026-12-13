import great_expectations.expectations as gxe
from great_expectations.expectations.row_conditions import Column

TABLE = "snapshot"
EXPECTATIONS = [
    gxe.ExpectColumnValuesToBeInSet(
        column="stage", value_set=[3],
        row_condition=(Column("poci_flag") == False) & (Column("impaired_flag") == True)),
    gxe.ExpectColumnValuesToNotBeNull(
        column="stage",
        row_condition=(Column("poci_flag") == False) & (Column("impaired_flag") == True)),
    gxe.ExpectColumnValuesToBeInSet(
        column="impaired_flag", value_set=[True],
        row_condition=(Column("poci_flag") == False) & (Column("stage") == 3)),
    gxe.ExpectColumnValuesToNotBeNull(
        column="impaired_flag",
        row_condition=(Column("poci_flag") == False) & (Column("stage") == 3)),
]
