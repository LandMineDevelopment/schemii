# Follow-ups from the terminal deployment review

## Recover interrupted load-test cleanup

The [load controller](../testing/load/controller.mjs) marks cleanup as running
before releasing fixtures and accounts. A failure can leave the controller alive
while every later cleanup request reports that cleanup is already running.

Coordinate with the [load fixture work](https://github.com/LandMineDevelopment/schemii/pull/249).
Keep the failed attempt and ownership records, block new workloads and let an
operator resume cleanup. Test a failed logout followed by explicit recovery.
Only the run’s remaining resources should be released.
