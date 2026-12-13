import pandas as pd
import pandera.pandas as pa

TABLE = "snapshot"


def schema(batch):
    first_event = batch["restructuring"].groupby("facility_id").event_date.min()

    def event_by_month_end(df):
        due = pd.to_datetime(df.facility_id.map(first_event))
        return ~(df.rr_flag.eq(True) & ~(due <= df.period + pd.offsets.MonthEnd(0)))

    return pa.DataFrameSchema(checks=[pa.Check(event_by_month_end)], strict=False)
