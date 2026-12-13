import pandera.pandas as pa

TABLE = "snapshot"


def schema(batch):
    ev = batch["restructuring"]
    event_key = set(ev.facility_id + "|" + (
        ev.event_date.dt.year * 12 + ev.event_date.dt.month).astype("float64").astype(str))

    def no_cure_by_event(df):
        mi = (df.period.dt.year * 12 + df.period.dt.month).astype("float64")
        at = lambda d: df.facility_id + "|" + (mi - d).astype(str)
        was_impaired = at(1).isin(at(0)[df.impaired_flag.eq(True)])
        return ~(was_impaired & at(0).isin(event_key) & ~df.impaired_flag.eq(True))

    return pa.DataFrameSchema(checks=[pa.Check(no_cure_by_event)], strict=False)
