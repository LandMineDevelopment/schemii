# Terminal deployment review

Track the work and acceptance evidence in [issue #322](https://github.com/LandMineDevelopment/schemii/issues/322).

1. Retire the device server, installer, release tools and launcher entry point together.
   Keep checks for the container runtime, authenticated HTTPS, resource budgets and CLI.
2. Review server and database boundaries, the three web products, AI integration,
   scripts, packaging, CI and documentation. Pair each confirmed defect with a
   regression check and keep larger proposals separate.
3. Test desktop and touch layouts against a disposable named instance. Preserve
   the published demo, existing deployments, user data and release history.
