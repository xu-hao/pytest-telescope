Invoke the installed `pytest-telescope` skill when configuring or diagnosing test-reuse caching, or when
designing module and test dependencies. Keep the whole repository acyclic (ADP), keep leaf contracts free
of plugin and entry-point imports (DIP), keep `conftest.py` thin with no eager `__init__.py` barrels (ISP),
and bound each edit's test blast radius. Enforce this with `[tool.pytest_telescope.hygiene]` and
`pytest-telescope check`, not custom graph tests; diagnose reruns: `pytest-telescope deps --blast-radius`.
