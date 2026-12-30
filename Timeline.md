# Sleep, oxygen and heart rate timelines

* `get_sleep_stages(date)` and `get_spo2_series(date)` use a local calendar day.
* `get_sleep_night(night_date)` returns both series from local noon on the evening date until the next noon. For example, use 2026-12-25 for the night ending on December 26. This window can include naps.
* `get_heart_rate_series(date, night=False)` returns dynamic heart rate in beats per minute. Set `night=True` for the same noon-to-noon window. Resting summaries are excluded.

Dates use YYYY-MM-DD. Times use HUAWEI_TZ and include their UTC offset. Compare instants in UTC, especially during clock changes. Intervals include their start and exclude their end. Only consecutive identical stages are merged. SpO2 values are interval averages in percent. Gaps do not imply normal oxygen levels or wakefulness.

Each tool returns JSON. Read rows according to columns. Pass next_page as page until null. Counts refer to the full window. sample_count counts unique valid samples before merging. skipped counts unsupported or malformed points in the source batch, which includes adjacent days. overlaps flags temporal collisions. Data is fetched on demand from the account, without device filtering. No interpolation or local health data archive is used.
