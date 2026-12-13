import pandera.pandas as pa

TABLE = "snapshot"


def schema(batch):
    ev = batch["restructuring"]
    month = (ev.event_date.dt.year * 12 + ev.event_date.dt.month).astype("float64").astype(str)
    key = ev.facility_id + "|" + month
    eligible = ev.moratorium_only.eq(False) & ev.akpk_flag.eq(False)
    any_event = set(key[eligible])
    large_event = set(key[eligible & (ev.retail_rate_increase_rm >= 50)])

    def flagged_to_ccris(df):
        row_key = df.facility_id + "|" + (
            df.period.dt.year * 12 + df.period.dt.month).astype("float64").astype(str)
        non_retail = df.segment.notna() & df.segment.ne("retail")
        qualifies = row_key.isin(large_event) | (non_retail & row_key.isin(any_event))
        return ~((df.stage >= 2) & qualifies & ~df.ccris_rr_flag.eq(True))

    return pa.DataFrameSchema(checks=[pa.Check(flagged_to_ccris)], strict=False)
