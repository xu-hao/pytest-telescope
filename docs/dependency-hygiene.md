# Dependency-graph hygiene and blast-radius ratchets

`pytest-telescope` caches a scoped test result across runs until one of the files in that
test's transitive input closure changes. Caching therefore pays off only when edits stay
localized in the dependency graph. Whenever packages form cross-package cycles, leaf
contracts import high-level plugins, or `conftest.py` and `__init__.py` files eagerly pull
unrelated subsystems into import time, a single file edit invalidates most of the suite
and cache hit rates collapse toward zero.

Because `pytest-telescope` already constructs the exact static definition-level dependency
graph used for sandbox views and cache keys, `python -m pytest_telescope check` and
`python -m pytest_telescope deps --blast-radius` evaluate architectural ratchets on that
same graph, eliminating drift between an external import linter and actual test
invalidation. See the
[configuration reference](specification.md#dependency-graph-hygiene) for every
`[tool.pytest_telescope.hygiene]` field.

## Objective and tradeoffs

**Objective function** (the quantity to make as small as possible): the **expected number
of scoped test-file runs per repository change**, measured in **test-file runs per
commit**. *Expected* means the probability-weighted average across edits: if half of
commits rerun 1 test file and half rerun 7 test files, the expected cost is 4.000
test-file runs per commit.

**Tradeoff:** narrowing dependency closures lowers invalidation blast radius (fewer
unaffected test files rerun per edit), at the price of **structural fragmentation**:
extra module boundaries, explicit protocol interfaces, and cross-file navigation. Pushing
a split past natural cohesion boundaries wastes engineering effort without saving test
runs when the split pieces still change together in the same commit or serve the exact
same set of tests.

**Assumptions:**

1. **Single-module edit arrival (baseline model):** each commit modifies one production
   module $m \in M$, drawn with edit probability $p(m)$ where $\sum_{m \in M} p(m) = 1$.
2. **Uniform per-file test cost (count metric):** each invalidated scoped test file costs
   1 unit run. Section 5 relaxes this when test runtimes differ sharply across suites.
3. **Sound static reachability:** the static definition-level graph (AST imports, fixture
   links, and declared `[tool.pytest_telescope.dependency_graph.edges]`) contains every
   runtime project dependency of each scoped test.
4. **Deterministic scoped tests:** when every resolved input in a test's closure is
   unchanged, re-executing the test would produce the same pass verdict as its cached
   record.

## Vocabulary and graph mechanics

Every check operates on one mathematical structure, the **definition-level dependency
graph** $G = (V, E)$:

- Each vertex $v \in V$ is a pair `(file.py, symbol)`, written `file.py::symbol`, where
  `symbol` is `<module>` (top-level statements executed when `file.py` is imported), a
  top-level function, class, or assignment name, or `ClassName.method_name`.
- Each directed edge $(u \to w) \in E$ means that loading or calling $u$ can statically
  execute or reference $w$. Every non-module definition `file.py::symbol` has an edge to
  `file.py::<module>` because importing or calling `symbol` loads `file.py` first, whereas
  `file.py::<module>` has **no** edge into `file.py::symbol` unless top-level code calls
  `symbol` at import time. Lazy local imports inside an uncalled function therefore stay
  isolated to that function's vertex.

For a scoped test file $t \in T_{\text{scoped}}$, its **transitive file closure**
$\operatorname{Cl}(t)$ is the set of all project files reachable in $G$ from $t$'s test
definitions, applicable `conftest.py` files, and declared inputs. Inverting that relation
over the production module set $M$ gives each module's **reverse-reachability set**
$R(m) = \{t \in T_{\text{scoped}} : m \in \operatorname{Cl}(t)\}$ — the exact scoped test
files invalidated when $m$ changes. Its **blast radius** is the count $B(m) = |R(m)|$ (in
test files) or normalized fraction $\beta(m) = B(m) / |T_{\text{scoped}}|$ in $[0, 1]$.
In an 8-test repository, a module reached by 2 test files has $B(m) = 2$ and
$\beta(m) = 2 / 8 = 0.250$.

A **strongly connected component (SCC)** is a maximal vertex subset $C \subseteq V$ in
which every vertex $u \in C$ has a directed path to every vertex $w \in C$ and back.
**Tarjan's SCC algorithm** partitions the entire graph into SCCs in exact linear time
$O(|V| + |E|)$ during a single iterative depth-first traversal by tracking each vertex's
discovery index and lowest reachable ancestor index (`lowlink`). Because mutual
reachability is transitive, every definition in an SCC shares the **exact same transitive
closure**: if three modules $m_1, m_2, m_3$ each have 2 dedicated test files and acquire a
3-hop cycle $m_1 \to m_2 \to m_3 \to m_1$, all three modules jump from $B = 2$
($\beta = 0.250$) to $B = 6$ ($\beta = 0.750$).

| Term | Plain engineering meaning | Verified example number |
| --- | --- | --- |
| Definition-level dependency graph $G = (V, E)$ | Directed graph of `file.py::symbol` definitions and static import/call/fixture references | 10-module reference project: $\lvert M \rvert = 10$ production files, $\lvert T_{\text{scoped}} \rvert = 8$ test files |
| Transitive closure $\operatorname{Cl}(t)$ | Every project file reachable from test file $t$; forms $t$'s sandbox view and cache key | `tests/billing/test_invoice.py` reaches 5 production files (`core` + `billing`) |
| Reverse reachability / blast radius $B(m)$, $\beta(m)$ | Number and fraction of scoped test files whose closure contains production module $m$ | `src/billing/tax.py`: $B = 2$ test files, $\beta = 2/8 = 0.250$ |
| Strongly connected component (SCC) | Maximal cycle of definitions where every member transitively reaches every other member | `invoice.py::issue <-> ledger.py::record`: 1 multi-file SCC of 2 files, 2 defs |
| Acyclic Dependencies Principle (ADP) | Multi-file and cross-package dependencies form a directed acyclic graph (0 multi-file SCCs) | Healthy repo: 0 multi-file SCCs (`max_scc_files = 0`); cyclic degradation: 2 SCCs |
| Dependency Inversion Principle (DIP) | Shared low-level contracts never import concrete high-level domains or plugins | Shortest BFS witness: `src/core/types.py::Money.pretty -> src/reporting/summary.py::render` (1 hop) |
| Interface Segregation Principle (ISP) | `conftest.py` and `__init__.py` expose only narrow local fixtures/exports, not whole-app barrels | Eager `src/core/__init__.py` barrel raises expected runs from $3.100$ to $8.000$ ($0\%$ cache hits) |
| Tightenable ratchet and headroom $U - y$ | Configured ceiling $U$ minus measured value $y$; lowering $U \leftarrow y$ locks in gains | Ceiling `max_blast_radius_files = 5`, measured $y = 3$: headroom $5 - 3 = 2$, suggested $3$ |

## Derivation from the smallest case

### Two modules and two tests

Start with the smallest nontrivial project: two production modules $M = \{m_1, m_2\}$ and
two scoped test files $T_{\text{scoped}} = \{t_1, t_2\}$, where $t_1$ tests $m_1$, $t_2$
tests $m_2$, and single-module commits hit each module equally often:
$p(m_1) = 0.5$ and $p(m_2) = 0.5$ ($0.5 + 0.5 = 1.0$).

Compare three dependency structures on this 2-module project:

1. **Decoupled DAG** ($m_1$ and $m_2$ have no edges between them):
   - Edit $m_1$ (probability $0.5$): $R(m_1) = \{t_1\}$, so $B(m_1) = 1$ test runs and
     $t_2$ is reused from cache.
   - Edit $m_2$ (probability $0.5$): $R(m_2) = \{t_2\}$, so $B(m_2) = 1$ test runs and
     $t_1$ is reused from cache.
   - Expected test runs per commit:

$$
E_{\text{DAG}} = 0.5 \times 1 + 0.5 \times 1 = 1.000 \text{ run}
$$

   Running plain uncached pytest always costs $2.000$ runs, so localized dependencies cut
   test execution by $50.0\%$.

2. **Mutual definition cycle** ($m_1\text{::}f \to m_2\text{::}g \to m_1\text{::}f$, with
   $t_1 \to m_1\text{::}f$ and $t_2 \to m_2\text{::}g$):
   - Both definitions collapse into one multi-file SCC $\{m_1\text{::}f, m_2\text{::}g\}$.
   - Now $\operatorname{Cl}_{\text{prod}}(t_1) = \{m_1, m_2\}$ and
     $\operatorname{Cl}_{\text{prod}}(t_2) = \{m_1, m_2\}$, so $B(m_1) = 2$ and
     $B(m_2) = 2$.
   - Expected test runs per commit:

$$
E_{\text{SCC}} = 0.5 \times 2 + 0.5 \times 2 = 2.000 \text{ runs}
$$

   Every production edit invalidates every test ($0.0\%$ cache hit rate), wiping out the
   entire benefit of caching while paying sandbox setup overhead.

3. **File-level cycle that is a definition-level DAG** ($m_1\text{::}f$ locally imports
   $m_2\text{::}\text{leaf}$, while an uncalled $m_2\text{::}\text{extra}$ locally imports
   $m_1\text{::}f$; $t_1$ calls $m_1\text{::}f$ and $t_2$ calls $m_2\text{::}\text{leaf}$):
   - A coarse file-level import checker sees $m_1 \leftrightarrow m_2$ as a 2-file cycle.
   - In the definition-level graph $G$, the path
     $m_2\text{::}\text{extra} \to m_1\text{::}f \to m_2\text{::}\text{leaf}$ has **no**
     return edge from `leaf` to `extra`: there are $0$ multi-file SCCs.
   - $\operatorname{Cl}_{\text{prod}}(t_1) = \{m_1, m_2\}$ and
     $\operatorname{Cl}_{\text{prod}}(t_2) = \{m_2\}$, so $B(m_1) = 1$ and $B(m_2) = 2$:

$$
E_{\text{def-DAG}} = 0.5 \times 1 + 0.5 \times 2 = 1.500 \text{ runs}
$$

   This is why `pytest-telescope check` runs Tarjan's SCC on the **definition-level**
   graph rather than on raw file-to-file import pairs: lazy local imports that break a
   true execution cycle are credited accurately instead of triggering false alarms.

### General closure–blast-radius duality

For any repository with production modules $M$ and scoped test files $T_{\text{scoped}}$,
define the reachability indicator $A_{t,m} \in \{0, 1\}$, equal to $1$ when
$m \in \operatorname{Cl}(t)$ and $0$ otherwise. Summing a column of $A$ counts a module's
blast radius $B(m) = \sum_{t \in T_{\text{scoped}}} A_{t,m}$; summing a row counts the
production closure size $|\operatorname{Cl}_{\text{prod}}(t)| = \sum_{m \in M} A_{t,m}$ of
one test file.

Under edit distribution $p(m)$ across $m \in M$, the expected number of invalidated scoped
test files per single-module change is exact:

$$
E[\text{runs}] = \sum_{m \in M} p(m) \, B(m) = |T_{\text{scoped}}| \sum_{m \in M} p(m) \, \beta(m)
$$

When edits are uniform across production modules ($p(m) = 1 / |M|$), exchanging the row
and column sums of $A_{t,m}$ gives the exact **closure–blast-radius identity**:

$$
\sum_{m \in M} B(m) = \sum_{t \in T_{\text{scoped}}} |\operatorname{Cl}_{\text{prod}}(t)|,
\qquad
E_{\text{uniform}}[\text{runs}] = \frac{1}{|M|} \sum_{m \in M} B(m)
= \frac{|T_{\text{scoped}}|}{|M|} \, \overline{|\operatorname{Cl}_{\text{prod}}|}
$$

Every term in these formulas guards against a concrete failure mode:

- **Why $p(m)$ separates foundational contracts from barrels:** if a tiny, frozen value
  object `src/core/types.py` has $B = 8$ ($100\%$ of tests) but changes in only
  $p = 0.01$ of commits, it contributes $0.01 \times 8 = 0.080$ expected test runs per
  commit. An actively edited feature barrel with the same $B = 8$ and $p = 0.25$
  contributes $0.25 \times 8 = 2.000$ expected runs — **25 times** higher cost. Without
  per-path `blast_radius_overrides`, you would either have to raise the global
  `max_blast_radius_files` ceiling to 8 (letting every feature module bloat to 8) or
  artificially duplicate `Money` across packages.
- **Why Tarjan's SCC must span the whole repository (`python_roots` and `edges`):** if
  `src/billing/invoice.py` calls `src/orders/ledger.py` and `ledger.py` calls back into
  `invoice.py`, running cycle detection on `src/billing` alone deletes the external vertex
  `ledger.py` and sees 0 cycles; running it on `src/orders` alone also sees 0 cycles. Only
  whole-repository Tarjan traversal over the union of `python_roots` and manual `edges`
  detects the cross-package SCC.
- **Why `conftest.py` and layer closures appear directly in $\sum_t |\operatorname{Cl}_{\text{prod}}(t)|$:**
  adding $k$ unrelated production files to a suite's `conftest.py` adds $k$ entries to row
  $\operatorname{Cl}_{\text{prod}}(t)$ for **every** test $t$ in that suite of size $S$,
  raising $\sum_m B(m)$ by $k \cdot S$ in a single import line.

### Co-change criterion: when splitting a module pays

Suppose a module $m$ currently reached by $R(m) = R_1 \cup R_2$ is split into two acyclic
modules $m_a$ (reached by $R_1$) and $m_b$ (reached by $R_2$). Conditioned on a commit
touching this subsystem, let $\alpha_a$ be the probability the commit edits only $m_a$,
$\alpha_b$ the probability it edits only $m_b$, and $\rho = 1 - \alpha_a - \alpha_b$ the
**co-change probability** that the commit edits both $m_a$ and $m_b$ together
($\alpha_a + \alpha_b + \rho = 1$).

Before splitting, any edit to $m$ reruns $|R_1 \cup R_2|$ test files. After splitting,
editing $m_a$ alone reruns $|R_1|$, editing $m_b$ alone reruns $|R_2|$, and editing both
reruns $|R_1 \cup R_2|$:

$$
E_{\text{split}} = \alpha_a |R_1| + \alpha_b |R_2| + \rho |R_1 \cup R_2|
$$

Subtracting $E_{\text{split}}$ from $|R_1 \cup R_2|$ using
$|R_1 \cup R_2| - |R_1| = |R_2 \setminus R_1|$ yields the exact expected test-run saving
per subsystem edit:

$$
\Delta E = |R_1 \cup R_2| - E_{\text{split}}
= \alpha_a |R_2 \setminus R_1| + \alpha_b |R_1 \setminus R_2|
$$

This equation tells you immediately when splitting **cannot** help:

1. **Identical reader sets ($R_1 = R_2$):** both $|R_2 \setminus R_1| = 0$ and
   $|R_1 \setminus R_2| = 0$, so $\Delta E = 0$ for every $\rho$. Splitting a cohesive
   module whose tests all exercise both halves saves **zero** reruns.
2. **Tightly coupled co-change ($\rho \to 1$, so $\alpha_a, \alpha_b \to 0$):** even when
   $|R_1 \setminus R_2|$ is large, two files that must be edited together in almost every
   commit (for example $\alpha_a = 0.05$, $\alpha_b = 0.05$, $\rho = 0.90$ with 2
   exclusive tests on each side) save only $\Delta E = 0.05 \times 2 + 0.05 \times 2 = 0.200$
   runs per subsystem edit — rarely worth doubling file indirection.

## Worked scenarios

All scenarios below run against one reference repository with $|M| = 10$ production
Python files across four packages under `src/` (`core`, `billing`, `orders`, `reporting`)
and $|T_{\text{scoped}}| = 8$ scoped test files across three configured suites (`billing`:
3 tests, `orders`: 3 tests, `reporting`: 2 tests), with lean per-suite `conftest.py`
files. Every figure is computed by running `pytest_telescope.hygiene.check_hygiene` and
`pytest_telescope.hygiene.blast_radius`.

### Healthy steady architecture

In the clean baseline, `src/core` holds `Money` (`src/core/types.py`) and imports nothing
from `billing`, `orders`, or `reporting`. Each domain package imports `core.types.Money`,
and `src/billing/invoice.py` calls `src/billing/tax.py` within `billing`.

```toml
[tool.pytest_telescope.hygiene]
max_scc_files = 0
max_scc_defs = 0
allow_cross_package_scc = false
forbid_scc_files = ["src/core/**"]
max_blast_radius_files = 3
max_blast_radius_fraction = 0.375

[tool.pytest_telescope.hygiene.conftest_max_files]
"*" = 3

[tool.pytest_telescope.hygiene.blast_radius_overrides]
"src/core/__init__.py" = 8
"src/core/types.py" = 8

[[tool.pytest_telescope.hygiene.layers]]
name = "core"
sources = ["src/core"]
max_files = 2
forbid = ["src/billing", "src/orders", "src/reporting"]
```

| Production module $m$ | $B(m)$ (tests) | $\beta(m)$ | Affected suites | Governing ceiling |
| --- | --- | --- | --- | --- |
| `src/core/__init__.py` | 8 | 1.000 | `billing`, `orders`, `reporting` | override `8` |
| `src/core/types.py` | 8 | 1.000 | `billing`, `orders`, `reporting` | override `8` |
| `src/orders/__init__.py` | 3 | 0.375 | `orders` | global `3` / `0.375` |
| `src/billing/__init__.py` | 2 | 0.250 | `billing` | global `3` / `0.375` |
| `src/billing/tax.py` | 2 | 0.250 | `billing` | global `3` / `0.375` |
| `src/orders/cart.py` | 2 | 0.250 | `orders` | global `3` / `0.375` |
| `src/reporting/__init__.py` | 2 | 0.250 | `reporting` | global `3` / `0.375` |
| `src/reporting/summary.py` | 2 | 0.250 | `reporting` | global `3` / `0.375` |
| `src/billing/invoice.py` | 1 | 0.125 | `billing` | global `3` / `0.375` |
| `src/orders/ledger.py` | 1 | 0.125 | `orders` | global `3` / `0.375` |

Here $\sum_{m \in M} B(m) = 31$ across $|M| = 10$ modules, giving
$E_{\text{uniform}}[\text{runs}] = 31 / 10 = 3.100$ test runs per edit ($61.25\%$ expected
cache reuse vs $8.000$ uncached runs). Across the 8 domain modules outside `src/core`,
$\sum B(m) = 15$, so an ordinary domain edit reruns only $15 / 8 = 1.875$ test files
($76.56\%$ cache reuse). `pytest-telescope check --strict-tighten` exits `0` with
`violation_count: 0` and `tightenable_count: 0`.

### Sudden degradation: upward import and cross-package cycle

Now introduce two common regressions:

1. A convenience helper `Money.pretty` added to `src/core/types.py` locally imports
   `reporting.summary.render` (violating Dependency Inversion between `core` and
   `reporting`, which already imports `Money`).
2. `src/billing/invoice.py::issue` imports `orders.ledger.record`, while `record` adds a
   negative-balance fallback importing `billing.invoice.issue` (a cross-package cycle).

`pytest-telescope check` immediately exits `1` (`violation_count: 16`), pinpointing both
architectural root causes and their blast-radius fallout:

- **Cross-package SCC 1 (2 files, 4 definitions, `['src/core', 'src/reporting']`):**
  `src/core/types.py::Money.pretty -> src/reporting/summary.py::render -> src/core/types.py::Money -> src/core/types.py::Money.pretty`
  (trips `max_scc_files`, `max_scc_defs`, `allow_cross_package_scc`, and
  `forbid_scc_files` on `src/core/**`).
- **Cross-package SCC 2 (2 files, 2 definitions, `['src/billing', 'src/orders']`):**
  `src/billing/invoice.py::issue -> src/orders/ledger.py::record -> src/billing/invoice.py::issue`.
- **Layer `core` `forbid` and `max_files` violations:** shortest BFS witness
  `src/core/types.py::Money.pretty -> src/reporting/summary.py::render`, and `core`
  closure doubles from `2` files to `4` files (ceiling `2`).
- **Cascade into `conftest_max_files` and blast radius:** `tests/billing/conftest.py`
  imported `Money`, so its static closure swells from `3` to `5` files (exceeding ceiling
  `3`), and `src/reporting/summary.py` jumps from $B = 2$ ($\beta = 0.250$, `['reporting']`)
  to $B = 8$ ($\beta = 1.000$, `['billing', 'orders', 'reporting']`). Total blast radius
  rises from $31$ to $48$ ($E_{\text{uniform}}$ worsens by $54.8\%$, from $3.100$ to
  $4.800$ runs per edit).

### Interface Segregation failures: eager `__init__.py` barrels and heavy `conftest.py`

Even **without** any cycle, Interface Segregation violations destroy cache locality:

| Anti-pattern | Multi-file SCCs | $\sum_{m} B(m)$ | $E_{\text{uniform}}[\text{runs}]$ | Primary diagnostic witness |
| --- | --- | --- | --- | --- |
| Healthy baseline | 0 | 31 | 3.100 | All 13 rules pass (`ok: true`) |
| Bloated `tests/reporting/conftest.py` importing `billing.invoice`, `orders.cart`, `orders.ledger` | 0 | 43 | 4.300 | `conftest_max_files` on suite `reporting`: measured `9` > ceiling `3`; top fan-out `tests/reporting/conftest.py::<module> -> src/billing/invoice.py::<module>` (`5` reachable files) |
| Eager `src/core/__init__.py` barrel re-exporting `invoice`, `cart`, `ledger`, `render` | 0 (or cyclic if re-entered) | 80 | 8.000 | Every single module reaches $B = 8/8$ ($\beta = 1.000$); top incoming edge `src/core/__init__.py::<module>` (`8` test files) |

Notice the barrel row: $\sum_m B(m) = 80 = 10 \times 8$, so $E_{\text{uniform}} = 8.000$
runs per edit. Because importing `core.types` always executes ancestor package initializer
`src/core/__init__.py::<module>`, turning `src/core/__init__.py` into a convenience barrel
silently forces every scoped test in all three suites to depend on the entire repository.

### Recovery and tightenable ratcheting (`--strict-tighten`)

Suppose a team starts from looser transitional ceilings while cleaning up legacy coupling:
`max_scc_files = 2`, `max_scc_defs = 4`, `conftest_max_files = {"*": 6}`,
`layers[core].max_files = 4`, `max_blast_radius_files = 5`, and
`max_blast_radius_fraction = 0.625`. Once the team extracts formatting out of `Money` and
breaks the `billing <-> orders` cycle, `pytest-telescope check` exits `0` (`ok: true`) and
emits six structured `tightenable` entries:

| Rule | Target | Configured ceiling $U$ | Measured $y$ | Headroom $U - y$ | Suggested new ceiling |
| --- | --- | --- | --- | --- | --- |
| `max_scc_files` | `*` | 2 | 0 | 2 | 0 |
| `max_scc_defs` | `*` | 4 | 0 | 4 | 0 |
| `conftest_max_files` | `*` | 6 | 3 | 3 | 3 |
| `layers.max_files` | `core` | 4 | 2 | 2 | 2 |
| `max_blast_radius_files` | `*` | 5 | 3 | 2 | 3 |
| `max_blast_radius_fraction` | `*` | 0.625 | 0.375 | 0.250 | 0.375 |

Running `pytest-telescope check --strict-tighten` exits `1` (`ok: false`) while any
`tightenable` entry remains, prompting the author to ratchet `pyproject.toml` down to the
suggested values in the same pull request so future changes cannot re-introduce a 2-file
SCC or 5-test blast radius.

### Cold start: adopting hygiene on an existing repository

When `[tool.pytest_telescope.hygiene]` is absent from `pyproject.toml`,
`pytest-telescope check` runs with `configured: false` and `rules_checked: 0`, exits `0`,
and prints the repository's current `summary` (`multi_file_scc_count`, `max_scc_files`,
`max_scc_defs`, `cross_package_scc_count`, `max_blast_radius_files`,
`max_blast_radius_fraction`). Pair it with `pytest-telescope deps --blast-radius --top 20`
to adopt ratchets incrementally without a flag-day rewrite:

1. Copy the measured `max_scc_files`, `max_scc_defs`, and `max_blast_radius_files` into
   `[tool.pytest_telescope.hygiene]` to freeze existing debt immediately.
2. Add `blast_radius_overrides` only for intentional shared foundation modules, then lower
   global `max_blast_radius_files` to the highest non-foundation module.
3. Break one cycle or barrel at a time and run `pytest-telescope check --strict-tighten`
   to lock each step downward until `max_scc_files = 0` and
   `allow_cross_package_scc = false`.

### When not to split cohesive code

Ratchets exist to prevent accidental coupling across boundaries, **not** to slice cohesive
algorithms into tiny files. The mechanism stays quiet — or splitting is actively harmful —
in three cases:

1. **Intra-file mutual recursion (mechanism does not activate):** a recursive-descent
   expression parser `src/orders/expr.py` where `parse_expr` calls `parse_term` and
   `parse_term` calls `parse_expr` forms a 2-definition SCC *within one file*. Because all
   ADP checks (`max_scc_files`, `max_scc_defs`, `allow_cross_package_scc`,
   `forbid_scc_files`) filter strictly to **multi-file** SCCs (`len(distinct_files) >= 2`),
   `multi_file_scc_count` remains `0` and `max_scc_files = 0` passes untouched. Splitting
   `parse_expr` and `parse_term` into two separate files would *create* a 2-file SCC where
   none existed!
2. **Cohesive domain module with identical test readers ($R_1 = R_2$) or high co-change
   ($\rho \approx 1$):** if every test of an invoice calculator exercises both line-item
   rounding and subtotal summation ($|R_2 \setminus R_1| = |R_1 \setminus R_2| = 0$), the
   co-change formula gives $\Delta E = 0.000$ runs saved. Keep them in one file.
3. **Stable foundational types (`src/core/types.py`):** `Money` has $B = 8/8$
   ($\beta = 1.000$) because every domain exchanges `Money` values, yet its churn rate
   $p(\text{types.py})$ is near zero. Duplicating `Money` per package would fracture type
   safety across seams; instead, grant `src/core/types.py` an explicit ceiling in
   `blast_radius_overrides` and protect it with a `core` leaf layer (`max_files = 2`,
   `forbid = [...]`) and `forbid_scc_files = ["src/core/**"]` so it stays small and pure.

### Boundary and corner cases

| Boundary case | Behavior and resulting verdict |
| --- | --- |
| Zero multi-file SCCs with `max_scc_files = 0`, `max_scc_defs = 0` | `measured = 0 == ceiling = 0`: passes (`exit 0`) with zero tightenable slack |
| Exact threshold match (`measured == ceiling`, e.g. `3 == 3` or `0.375 == 0.375`) | Passes (`exit 0`), including under `--strict-tighten` |
| Zero scoped test files (`default_scoped = false` with no scoped cases) | `scoped_test_file_count = 0`; every module reports `test_file_count = 0` and `test_file_fraction = 0.0` without division by zero |
| Single-root multi-package vs multi-root monorepo (`python_roots`) | `_package_boundary` distinguishes both separate `python_roots` entries and top-level packages under a shared root (`src/billing` vs `src/orders`) |
| Malformed config (unknown key, negative int, fraction `<= 0` or `> 1`, empty layer `sources`, invalid `a.py::123`) | Fails closed during configuration load with `DeclarationError` (`status: "declaration_error"`, `exit 4`) |

## Limits

| Reality gap | What goes wrong | What bounds it |
| --- | --- | --- |
| Computed dynamic imports (`importlib.import_module(name)`), reflection, or child-process scripts (breaks Assumption 3) | Static AST summary sees no edge, under-counting closure and hiding a cycle or forbidden hop from `check` | Bubblewrap mounts only statically discovered and declared `/project` files (`default_scoped = true`), so an undeclared runtime import fails immediately with `ModuleNotFoundError` or `FileNotFoundError` during `run`; declare missing links in `[tool.pytest_telescope.dependency_graph.edges]` |
| Conditional runtime branches (`if debug: import heavy`) and decorated annotations without PEP 563 | Static analysis takes the conservative union across `if`/`else`/`try` branches, over-approximating closure and blast radius | `if TYPE_CHECKING:` and `if __name__ == "__main__":` blocks are skipped automatically, and `from __future__ import annotations` skips undecorated function annotations at `<module>` import time |
| Non-uniform module edit frequencies $p(m)$ (breaks Assumption 1) | A single global `max_blast_radius_files` treats zero-churn core types identically to high-churn feature modules | Explicit `[tool.pytest_telescope.hygiene.blast_radius_overrides]` grants ratcheted ceilings to named core paths/globs while keeping the global default low |
| Multi-file commits (breaks Assumption 1) | A commit touching $m_1$ and $m_2$ together reruns $\lvert R(m_1) \cup R(m_2) \rvert \le B(m_1) + B(m_2)$, so single-module blast radii do not add linearly | Subadditivity means bounding each $B(m) \le U$ still bounds any $k$-file commit to at most $\min(\lvert T_{\text{scoped}} \rvert, k U)$ test files |
| Non-uniform test-file runtimes (breaks Assumption 2) | Invalidating 1 slow end-to-end test file can cost more wall-clock seconds than invalidating 5 fast unit test files | Pass `--suite NAME` to `check` and `deps --blast-radius` and set per-suite `conftest_max_files` to bound slow integration suites tighter than fast unit suites |
| Non-Python data/template blast radius | `deps --blast-radius` ranks Python production modules (`.py`), not shared JSON/SQL fixtures declared via `bundles` or `defaults` | Inspect shared data-file fan-out in `python -m pytest_telescope plan` (`declaration_shared_inputs` and `dependency_graph.shared_inputs`) |

## Verification

Every numeric table and witness path in this report is recomputed and asserted against the
live implementation by `tests/test_hygiene.py`. From an active development environment,
rerun:

```sh
pytest tests/test_hygiene.py -k report_scenarios
```
