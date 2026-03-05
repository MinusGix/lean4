# Build Performance Analysis

Investigation into Lean 4 build times, focusing on what makes compilation slow
and what could be improved. Performed on a ThinkPad T490s (2026-02-27).

## Build Time Breakdown

Total serial build time across 4058 completed steps (before OOM at step 4065/4449):

| Category | Steps | Serial Time |
|----------|-------|-------------|
| Lean compilation (.lean → .olean) | 2041 | 160 min |
| C object compilation (.c → .o) | 2017 | 244 min |
| **Total** | **4058** | **403 min** |

C object compilation dominates at **60% of total serial build time**. These are
the generated C files produced by the Lean-to-C backend, compiled by GCC.

## Slowest Individual Steps

Top 15 by wall time (parallel build, approximate):

| Time | Step | Type |
|------|------|------|
| 153s | Std.Data.DTreeMap.Internal.Lemmas | Lean |
| 153s | Lean.Elab.DocString.Builtin:c.o | C |
| 145s | Lean.Elab.App:c.o | C |
| 140s | Lean.Elab.DocString:c.o | C |
| 136s | Lean.Meta.ExprDefEq:c.o | C |
| 133s | Lean.Elab.Do.Legacy:c.o | C |
| 131s | Std.Data.DTreeMap.Internal.Operations:c.o | C |
| 122s | Lean.Elab.StructInst:c.o | C |
| 117s | Lean.Meta.Sym.Simp.EvalGround:c.o | C |
| 113s | Std.Tactic.BVDecide.Bitblast...Lemmas | Lean |
| 106s | Lean.Meta.Basic:c.o | C |
| 104s | Lean.Meta.Tactic.Simp.BuiltinSimprocs.UInt:c.o | C |
| 103s | Std.Data.DHashMap.Internal.RawLemmas | Lean |
| 103s | Lean.PrettyPrinter.Delaborator.Builtins:c.o | C |
| 103s | Lean.Elab.Match:c.o | C |

The slowest Lean steps are proof-heavy libraries (DTreeMap, BVDecide, DHashMap
lemmas). The slowest C steps are elaboration and pretty-printing modules.

## GCC Phase Breakdown

Tested on `Lean/Elab/DocString/Builtin.c` (3.0MB, 82K lines):

| Phase | Time | Notes |
|-------|------|-------|
| Parse (`-fsyntax-only`) | 0.2s | Negligible |
| `-O0` (codegen only) | 2.7s | Baseline |
| `-O1` | 9.9s | 3.7x over -O0 |
| `-O2` | 17.5s | 6.5x over -O0 |

Parsing is trivially fast. Nearly all time is in GCC's optimization passes.

### GCC -O2 Pass Breakdown (`-ftime-report`)

Top passes by wall time for DocString/Builtin.c:

| Wall Time | Pass | Notes |
|-----------|------|-------|
| 19.6s | callgraph functions expansion | Per-function optimization pipeline (89% of total) |
| 2.2s | callgraph ipa passes | Interprocedural analysis |
| 1.5s | dominator optimization | |
| 1.2s | integrated RA | Register allocation |
| 1.2s | backwards jump threading | |
| 1.0s | scheduling 2 | Instruction scheduling |
| 0.8s | tree VRP | Value range propagation |

No single pass is the bottleneck — it's the aggregate cost of running many
passes over code with pathological structure (see below).

## GCC vs Clang Comparison

Tested on the same three files (user CPU time):

| File | GCC -O1 | Clang -O1 | GCC -O2 | Clang -O2 |
|------|---------|-----------|---------|-----------|
| Elab.App (2.7MB) | 8.9s | ~24s | 15.6s | ~24s |
| Parser.Term (4.8MB) | 5.5s | ~8.5s | 7.7s | ~7.4s |
| DocString.Builtin (3.0MB) | 9.7s | ~21s | 17.3s | ~23s |

**GCC is ~2x faster than Clang** on most of these files at -O1. Clang also
shows minimal improvement from -O2 to -O1, while GCC nearly halves.

Conclusion: **GCC at -O1 is the best option for fast dev builds.** Since
`zig cc` is clang under the hood, it would not help either.

## Generated C Code Structure

Analysis of `Lean/Elab/DocString/Builtin.c`:

- 82K lines, 3001 function declarations, 1479 function bodies
- 1226 `___boxed` wrappers (83% of exports)
- Largest generated C files by size:

| File | Size |
|------|------|
| Lean/Parser/Term.c | 4.8MB |
| Lean/Elab/Structure.c | 3.6MB |
| Lean/Parser/Command.c | 3.5MB |
| Lean/Elab/DocString/Builtin.c | 3.0MB |
| Lean/Elab/MutualInductive.c | 3.0MB |

### Function Size Distribution (DocString/Builtin.c)

| Size | Count | % of functions |
|------|-------|----------------|
| 1-5 lines | 282 | 19% |
| 6-10 lines | 714 | 48% |
| 11-50 lines | 223 | 15% |
| 51-500 lines | 234 | 16% |
| 500-1000 lines | 22 | 1.5% |
| 1000+ lines | 4 | 0.3% |

67% of functions are under 10 lines, but the 4 functions over 1000 lines
dominate optimizer time.

### Pathological Code Patterns

**1. Monster functions with hundreds of variables**

The largest function (`l_Lean_Doc_name`) is 2034 lines with:
- 438 unique local variables (`x_1` through `x_438`)
- 59 block labels
- 124 goto jumps

This comes from match compilation producing a flat CFG with forward gotos.
All variables are in scope simultaneously, which is worst-case for register
allocation and dataflow analysis. Example structure:

```c
LEAN_EXPORT lean_object* l_Lean_Doc_name(...12 params...) {
_start:
{
lean_object* x_14;
// ...
if (lean_obj_tag(x_14) == 0) {
    lean_object* x_15; lean_object* x_16; uint8_t x_17; uint8_t x_430;
    x_15 = lean_ctor_get(x_14, 0);
    x_430 = !lean_is_exclusive(x_14);
    if (x_430 == 0) {
        x_16 = x_14; x_17 = x_430; goto block_429;
    } else {
        lean_inc(x_15); lean_dec(x_14);
        x_16 = lean_box(0); x_17 = x_430; goto block_429;
    }
    block_429: {
        // ... 400+ more variables declared here ...
        // ... deeply nested if/else with gotos ...
    }
}}}
```

**2. Massive specialization / monomorphization**

Generic functions (e.g. `PersistentHashMap.contains`) are specialized at each
call site and emitted into the calling module's C file. Symbol names encode
the full specialization path:

```
l_Lean_PersistentHashMap_containsAtAux___at___00Lean_PersistentHashMap_containsAux
___at___00Lean_PersistentHashMap_contains___at___00__private_Lean_ExtraModUses_0__
Lean_recordExtraModUseCore___at___00Lean_recordExtraModUseFromDecl___at___00
__private_Lean_Elab_DocString_Builtin_0__Lean_Doc_elabExtraTerm_spec__0_spec__0
_spec__1_spec__3_spec__7___redArg
```

The same data structure logic is re-compiled in dozens of modules.

**3. Boxed wrappers**

Every function with unboxed parameters (uint8_t, size_t, etc.) gets a trivial
`___boxed` wrapper that boxes/unboxes arguments and calls the real function.
1226 of these in a single file — individually cheap but adding up.

## Potential Improvements

### Safe / mechanical (no semantic risk)

1. **Split large translation units.** Instead of one 82K-line .c file per
   Lean module, emit multiple smaller files. This improves parallelism and
   reduces per-file optimizer cost (many passes are superlinear). The
   `___boxed` wrappers and `_init_` functions could go in separate TUs.

2. **Use -O1 for generated C in dev builds.** The generated C is essentially
   an IR — the hot paths are in the handwritten C++ runtime. -O1 is ~2x
   faster than -O2 with minimal runtime impact.

3. **Reduce variable liveness ranges.** The `block_N:` / `goto block_N`
   pattern puts all variables in scope simultaneously. If the codegen reused
   variable names in disjoint code paths, GCC's register allocator and
   dataflow passes would scale better.

### Medium risk (requires careful testing)

4. **Share monomorphized specializations.** Common specializations of
   `PersistentHashMap`, `Array.forIn`, etc. could be compiled once into a
   shared object rather than re-emitted in every module that uses them.

5. **Emit structured control flow.** Replace the flat `goto block_N` pattern
   with nested `if/else` or `switch` where possible. This gives the optimizer
   better hints about control flow structure.

### Long-term

6. **Native LLVM backend.** The `-DLLVM=ON` backend exists (requires LLVM 19)
   but is off by default and doesn't eliminate C from the bootstrap. Full
   native compilation would skip the C intermediate entirely.

## Reproduction

```bash
# Build with timing
sudo apt install moreutils
cmake --preset release -DCMAKE_BUILD_TYPE=RelWithDebInfo --fresh
make -j$(nproc) -C build/release 2>&1 | ts '%.s' | tee build_timings.txt

# Sort by slowest steps
grep '✔' build_timings.txt | \
  sed -E 's/.*✔ \[([0-9]+)\/[0-9]+\] (.*) \(([0-9.]+)(ms|s|m)\)/\3 \4 \2/' | \
  awk '{ if ($2=="ms") t=$1/1000; else if ($2=="s") t=$1; else t=$1*60;
         printf "%6.1fs  %s\n", t, $3 }' | sort -rn | head -30

# Profile a single generated C file
INCLUDE_DIR=build/release/stage1/include
gcc -O2 -c -I$INCLUDE_DIR build/release/stage1/lib/temp/Lean/Elab/App.c \
  -o /dev/null -ftime-report 2>&1 | sort -k5 -rn | head -20

# Compare optimization levels
time gcc -fsyntax-only -I$INCLUDE_DIR <file>.c   # parse only
time gcc -O0 -c -I$INCLUDE_DIR <file>.c -o /dev/null
time gcc -O1 -c -I$INCLUDE_DIR <file>.c -o /dev/null
time gcc -O2 -c -I$INCLUDE_DIR <file>.c -o /dev/null
```

## TU Splitting Experiment

Tested splitting the 5 largest generated .c files into N+1 parts (1 base file
with globals/init + N chunks with exported function bodies). Compiled with
GCC -O2 on a ThinkPad T490s (4 cores). See `script/bench_split_tu.py`.

### Results: Sequential (total CPU time)

| File | Baseline | 2 chunks | 4 chunks | 8 chunks |
|------|----------|----------|----------|----------|
| DocString/Builtin.c (3.1MB) | 18.9s | 20.5s (1.11x) | 21.6s (1.17x) | 22.5s (1.22x) |
| Structure.c (3.6MB) | 25.4s | 25.8s (1.02x) | 25.6s (1.01x) | 26.5s (1.04x) |
| MutualInductive.c (3.0MB) | 21.6s | 21.8s (1.01x) | 21.7s (1.00x) | 22.4s (1.03x) |
| Parser/Term.c (4.9MB) | 9.7s | 9.6s (0.99x) | 11.8s (1.22x) | 12.0s (1.24x) |
| Parser/Command.c (3.5MB) | 7.0s | 7.8s (1.10x) | 8.6s (1.21x) | 8.6s (1.22x) |

Total CPU time stays roughly constant or increases slightly (1-22% overhead
from redundant forward declarations in each chunk). **GCC's optimizer is
essentially linear in function count** — splitting doesn't reduce per-function
optimization cost.

### Results: Parallel (-j4, wall time)

| File | Baseline | 2 chunks | 4 chunks | 8 chunks |
|------|----------|----------|----------|----------|
| DocString/Builtin.c | 18.9s | 13.3s (**1.42x**) | 10.4s (**1.82x**) | 11.8s (1.60x) |
| Structure.c | 25.4s | 16.8s (**1.51x**) | 11.6s (**2.19x**) | 12.0s (**2.11x**) |
| MutualInductive.c | 21.6s | 14.7s (**1.47x**) | 10.9s (**1.99x**) | 10.4s (**2.08x**) |
| Parser/Term.c | 9.7s | 7.5s (**1.30x**) | 8.2s (1.18x) | 8.5s (1.14x) |
| Parser/Command.c | 7.0s | 5.8s (**1.21x**) | 6.1s (1.16x) | 6.0s (1.17x) |

### Key Findings

1. **Parallelism is the only win.** Total CPU time doesn't decrease (optimizer
   cost is linear per function). But splitting lets you compile chunks in
   parallel, reducing wall time by up to 2.2x.

2. **Files with large function bodies benefit most.** Structure.c and
   MutualInductive.c (which have big functions but few _init_ functions) see
   ~2x wall speedup. Parser/Term.c and Command.c (which have many small
   _init_ functions, creating a large base file) benefit less because the
   base file dominates.

3. **4 chunks is the sweet spot.** Beyond that, diminishing returns from
   chunk overhead. With 4 chunks on a 4-core machine, the chunks compile in
   parallel while the base file (always sequential) is small enough not to
   dominate.

4. **The base file is the bottleneck for parser modules.** Parser/Term.c has
   2101 _init_ functions vs 1801 export functions — the base file contains
   most of the code (40K of 56K lines) and can't be parallelized further.

5. **Symbol correctness verified.** All split builds pass `nm` symbol
   comparison against the original .o file.

### Implications for Implementation

The splitting approach is most valuable for **elaboration modules** (Structure,
MutualInductive, DocString, App, ExprDefEq) where the function bodies are
large and _init_ functions are relatively few. For parser modules, the win is
smaller because of the heavy base file.

A production implementation should:
- Only split modules where export functions dominate (ratio of export to _init_)
- Target 4 chunks for machines with 4+ cores
- Consider keeping _init_ functions with their callers rather than in the base
  file to reduce base file size for parser-heavy modules

## Variable Index Reuse (normalizeIdsForC)

Added `Decl.normalizeIdsForC` which resets the variable counter at case
alternative boundaries during IR variable renumbering. Since each case
alternative is emitted in its own `{ }` scope in the generated C, variables
in disjoint branches can safely share indices. Join point IDs use a separate
counter that is never reset (C labels are function-scoped).

### Impact on Variable Counts

| File | Old Max Idx | New Max Idx | Reduction |
|------|-------------|-------------|-----------|
| DocString/Builtin.c | 438 | 264 | 40% |
| Structure.c | 719 | 414 | 42% |
| MutualInductive.c | 874 | 388 | **56%** |
| Parser/Term.c | 121 | 111 | 8% |
| Parser/Command.c | 120 | 110 | 8% |

### Impact on GCC Compile Time

**No measurable improvement.** GCC already performs its own liveness analysis
via SSA internally — the `{ }` scopes already tell GCC about variable
lifetimes. Reusing names doesn't give it new information. The optimization
cost is driven by function body complexity (operations, control flow graph),
not by variable name count.

The change may still marginally help with stack frame sizes at runtime
(easier for GCC to reuse stack slots for same-named variables in different
scopes).

## Monomorphization Duplication Analysis

### The Problem

Lean's specializer creates per-call-site copies of generic functions. When
`PersistentHashMap.find?` is called with `Name → Expr` types, a new
specialization is generated and named after the **call site**, not the types:

```
l_Lean_PersistentHashMap_find_x3f___at___00Lean_MetavarContext_findUserName_x3f_spec__0
l_Lean_PersistentHashMap_find_x3f___at___00Lean_MVarId_isAssigned_spec__0
```

These two functions have **identical generated C bodies** (after normalizing
identifier names) because they specialize the same generic for the same types.
But the compiler generates and GCC compiles both independently.

### Scale of Duplication

Measured across all generated `.c` files in `build/release/stage1/lib/temp/Lean/`:

| Operation | Total Specializations | Unique Bodies | Redundant | % Redundant |
|-----------|----------------------|---------------|-----------|-------------|
| PersistentHashMap.containsAux | 680 | 17 | 663 | **97%** |
| PersistentHashMap.insertAux | 1068 | 31 | 1037 | **97%** |
| PersistentHashMap.find? | 628 | 20 | 608 | **96%** |
| PersistentHashMap.findAux | 632 | 28 | 604 | **95%** |
| PersistentHashMap.insert | 536 | 21 | 515 | **96%** |
| PersistentHashMap.contains | 680 | 17 | 663 | **97%** |

**~3500 specializations for PersistentHashMap alone, with only ~120 unique
function bodies.** ~95-97% are structurally identical duplicates.

The total codebase has ~27,500 unique `spec__` function signatures and
~158,000 total function definitions. The duplication extends beyond
PersistentHashMap to HashMap, DHashMap, Array operations, etc.

### Why It Happened: Cross-Module Spec Cache Visibility

The specializer (`src/Lean/Compiler/LCNF/Specialize.lean`) maintains a
persistent cache (`specCacheExt`) that maps normalized LCNF expressions
to specialization names. **Within a module**, this cache is effective —
if two call sites specialize the same generic with the same types, the
second call reuses the first's specialization.

The problem was **cross-module**: the spec cache was exported only at
`.private` OLean level. Since the stdlib uses regular `import` (not
`import all`), each module independently re-specialized the same generics
for the same types, producing structurally identical but independently
compiled specializations.

### Fix: Cross-Module Spec Cache Export (Implemented)

Two changes in `src/Lean/Compiler/LCNF/Specialize.lean`:

1. **Export spec cache at all OLean levels** (line 34): Changed
   `exportEntriesFnEx?` to always export cache entries instead of
   filtering to `.private` only.

2. **Mark spec constants as public and transparent** (after `cacheSpec`):
   Call `setDeclPublic` and `setDeclTransparent` on new spec constants
   so their definitions are exported at `.exported` level alongside the
   cache entries. Without this, importing modules get dangling references
   — the cache points to a constant whose definition was filtered out by
   `isDeclPublic` in the `baseExt` export logic.

### Impact: Stage1 vs Stage2 Comparison (GitHub Codespaces, 4 cores)

Stage1 is built by stage0 (no spec sharing). Stage2 is built by stage1
(with spec sharing active).

| Metric | Stage1 | Stage2 | Change |
|--------|--------|--------|--------|
| Spec definitions in C (`_at_` exports) | 175,428 | 96,655 | **-45%** |
| Total C file size | 441 MB | 372 MB | **-15.6%** |
| Total GCC time (sum of all :c.o) | 6,318s | 5,314s | **-15.9%** |

Per-module spec reductions (top movers):

| Module | Stage1 specs | Stage2 specs | Change |
|--------|-------------|-------------|--------|
| Lean.Elab.MutualDef | 1,964 | 912 | -54% |
| Lean.Elab.App | 1,646 | 726 | -56% |
| Lean.Elab.Structure | 2,034 | 1,130 | -44% |
| Lean.Elab.MutualInductive | 1,988 | 1,170 | -41% |
| Lean.Elab.StructInst | 1,386 | 672 | -51% |
| Lean.Elab.BuiltinDo.Match | 584 | 94 | -84% |

GCC time for slowest files:

| Module | Stage1 | Stage2 | Change |
|--------|--------|--------|--------|
| Lean.Meta.Tactic.FunInd | 71s | 56s | -21% |
| Lean.Elab.Structure | 54s | 42s | -22% |
| Lean.Elab.DocString.Builtin | 51s | 37s | -27% |
| Lean.Elab.App | 45s | not in top 15 | large drop |
| Lean.Elab.MutualInductive | 45s | not in top 15 | large drop |

### Remaining Duplication Analysis

After spec sharing, cross-module duplication is minimal: the most
duplicated spec body appears at most ~10 times (down from hundreds).
The 96,655 remaining specs are overwhelmingly unique per-module.

Notable outlier: `Lake/Load/Toml.c` has 1,912 specs (barely changed from
1,954) because its specs are unique JSON/TOML decoding specializations
for Lake-specific config types (642 specs for `PackageConfig.decodeToml`
alone). These aren't duplicated upstream.

The new bottleneck modules for GCC time are no longer spec-heavy. They
are either proof-heavy (Grind.Arith.Cutsat.Proof, DTreeMap.Operations,
UInt.Lemmas) or parser-heavy (Parser/Term.c at 4.9MB barely changed).

### Key Source Files

- `src/Lean/Compiler/LCNF/Specialize.lean` — specializer, spec cache,
  `specCacheExt` (line 30), `specializeApp?` (line 397)
- `src/Lean/Compiler/LCNF/PhaseExt.lean:96-105` — `baseExt` export logic
- `src/Lean/Compiler/LCNF/PublicDeclsExt.lean` — `setDeclPublic`
- `src/Lean/Compiler/LCNF/Visibility.lean` — `inferVisibility`,
  `markDeclPublicRec`

## Closed Term Duplication Analysis

### The Problem

The compiler extracts constant sub-expressions from function bodies into
`___closed` static declarations (`extractClosed` pass in the LCNF mono
phase). Within a module, these are deduplicated via `closedTermCacheExt`.
But **across modules, there is no sharing** — `closedTermCacheExt` is a
plain `EnvExtension` (not persistent), so each module starts with an
empty cache.

### Scale

Measured across all stage2 C files:

| Metric | Count |
|--------|-------|
| Total `___closed` references | 511,267 |
| Total `static` declaration lines | 369,320 |
| Total C lines | 9,516,738 |
| `static` as fraction of total | ~4% |

Common Lean `Name` components are duplicated extensively:

| String | Modules emitting it as `lean_string_object` |
|--------|---------------------------------------------|
| "Lean" | 737 |
| "Tactic" | 352 |
| "Elab" | 228 |
| "Meta" | 161 |

Each qualified name reference (e.g. `` `Lean.Meta.Tactic.Grind ``)
generates a chain of `lean_string_object` + `lean_ctor_object` (Name.str)
pairs, one per component. The same chain is independently constructed
in every module that references the name.

### How Closed Terms Are Generated

Two passes work together:

1. **`extractClosed`** (LCNF mono phase, `ExtractClosed.lean`): Walks
   function bodies and extracts constant sub-expressions (string
   literals, nat literals, constructor applications with constant args,
   Name chains, array literals). Creates zero-parameter LCNF
   declarations named `parentDecl._closed.N`. Deduplicates within a
   module via `closedTermCacheExt` (maps `Expr -> Name`).

2. **`detectSimpleGround`** (LCNF impure phase, `SimpleGroundExpr.lean`):
   Examines all zero-parameter declarations and tries to compile them
   into `SimpleGroundExpr` — a structured representation that can be
   emitted as compile-time C `static const` initializers (zero runtime
   cost). Covers strings, constructors, partial applications, Name
   chains, and array literals.

### Three C Emission Patterns

At C emission time (`EmitC.lean`), each declaration is categorized:

1. **SimpleGround** — `static const` struct literals in `.rodata`. Zero
   runtime init. Emitted with `static` visibility (file-scoped,
   invisible to other TUs).

2. **ClosedTerm** (non-SimpleGround) — `lean_once_cell_t` lazy init.
   A `_init_` function computes the value on first access. NOT
   initialized in `runtime_initialize`.

3. **Regular** — eagerly initialized in `runtime_initialize`.

Most closed terms containing only strings, names, and small constructors
become SimpleGround (pattern 1). This is the dominant pattern.

### Why It Happened: Non-Persistent Extension Caches

Two non-persistent extensions blocked sharing:

- **`closedTermCacheExt`** (`ClosedTermCache.lean`): Was a plain
  `EnvExtension`, not `PersistentEnvExtension`. The `Expr -> Name`
  mapping was lost between modules. Each module independently extracted
  identical closed terms.

- **`simpleGroundDeclExt`** (`SimpleGroundExpr.lean`): Also a plain
  `EnvExtension`. Downstream modules didn't know which upstream
  declarations were simple ground expressions.

Additionally, SimpleGround closed terms were emitted with `static`
visibility in C, making them invisible to other translation units even
if the sharing metadata had existed.

### Bottleneck Modules

**Parser modules** (Parser/Term.c — 4.9MB, 56K lines):
- 17,594 `___closed` closures (parser/syntax constant objects)
- 6,787 formatter + 6,678 parenthesizer functions
- `runtime_initialize_Lean_Parser_Term` is **2,493 lines**
- Almost zero specs (8 total). Size comes entirely from parser
  combinator framework generating formatter/parenthesizer/closure
  boilerplate per `syntax` declaration.

**Proof-heavy modules** (Cutsat/Proof.c — 38K lines, 47s GCC):
- 1,949 `___closed` closures, mostly Name/Syntax construction
- 762 closures from a single `declare!` macro, building qualified
  name chains character by character
- 586 closures from `mkMulEqProof_goVar` (proof term fragments)
- Functions are moderate (max 106 lines); volume drives GCC time

**Data structure modules** (DTreeMap/Operations.c — 44K lines, 41s GCC):
- Only 126 `___closed`, 493 functions, max 58 lines each
- Size from combinatorial variants: each operation has regular/`!`
  (in-place)/`_redArg` versions. 493 functions at ~80ms GCC each = 41s.
- No pathological codegen, just a big module. GCC time is the expected
  aggregate.

### Fix: Cross-Module Closed Term Sharing (Implemented)

Same pattern as the spec cache fix. Five coordinated changes:

1. **Convert `closedTermCacheExt` to persistent** (`ClosedTermCache.lean`):
   Changed from `EnvExtension` to `SimplePersistentEnvExtension`. The
   `Expr -> Name` mapping now persists across modules via OLean files.
   Uses `replayOfFilter` to skip entries already in the cache by key.

2. **Convert `simpleGroundDeclExt` to persistent** (`SimpleGroundExpr.lean`):
   Same conversion. Importing modules now know which upstream declarations
   are SimpleGround and can emit `extern` references instead of
   re-creating them.

3. **Mark closed terms as public** (`ExtractClosed.lean`):
   Call `setDeclPublic` on newly extracted closed terms so their IR
   declarations pass the `isDeclPublic` filter in `declMapExt`'s export
   logic. This makes them available to importing modules as extern stubs.

4. **Handle imported closed terms in C emission** (`EmitC.lean`):
   - Imported SimpleGround terms: emit `extern const lean_object` for
     both the `_value` struct (needed for static initializer address
     references) and the pointer.
   - Imported non-SimpleGround closed terms: emit `extern` pointer
     declaration. The value is already initialized by the exporting
     module, so no `lean_once_cell_t` is needed.
   - Local public SimpleGround terms: change from `static` to
     `LEAN_EXPORT` visibility so other modules can link against them.
   - Local public non-SimpleGround closed terms: eagerly initialize
     in `runtime_initialize` (instead of lazy `lean_once_cell_t`) so
     the value is available to importing modules at init time.
   - Pre-emit pass for imported `_value` structs: recursively walk
     SimpleGround expression trees to emit `extern` declarations for
     `_value` structs referenced transitively by local static
     initializers.
   - Track local vs imported declarations via `modDecls : NameSet` in
     the emitter context (cannot use `isDeclPublic` because
     `publicDeclsExt` is not persistent).

5. **Preserve IR bodies for closed terms** (`CompilerM.lean`):
   Modified `declMapExt.exportEntriesFnEx?` to keep full IR bodies for
   closed term declarations (like `meta` declarations). The interpreter
   needs these bodies to execute closed terms across module boundaries.
   Without this, imported closed terms would have extern stubs with no
   executable body.

6. **Handle visibility in LLVM backend** (`EmitLLVM.lean`):
   Changed visibility from `hidden` to `export` for public closed terms
   so they are visible across shared library boundaries.

### Impact: Stage1 vs Stage2 Comparison (GitHub Codespaces, 4 cores)

Stage1 is built by stage0 (no cross-module sharing). Stage2 is built
by stage1 (with both spec sharing and closed term sharing active).

| Metric | Stage1 | Stage2 | Change |
|--------|--------|--------|--------|
| Total C file size | 441 MB | 325 MB | **-26.4%** |
| `___closed` references | 547,046 | 459,347 | **-16.0%** |
| `static` closed decls | 38,476 | 0 | **-100%** |
| `lean_once_cell_t` cells | 40,265 | 1 | **-99.99%** |
| Static const objects | 132,373 | 21,084 | **-84.1%** |
| `_init_` functions | 38,545 | 23,539 | -38.9% |
| `LEAN_EXPORT` closed decls | 69 | 23,539 | shared across modules |
| `extern` closed decls | — | 6,853 | imported references |

Note: Stage1 vs Stage2 captures the combined effect of **both** spec
sharing and closed term sharing (since stage0 has neither). Spec sharing
alone accounted for 15.6% C size reduction (441 MB to 372 MB); the
additional closed term sharing contributes ~10.7% (372 MB to 325 MB).

Per-module C size reductions (top movers):

| Module | Stage1 | Stage2 | Change |
|--------|--------|--------|--------|
| Lean.Meta.Tactic.Grind.Order.Internalize | 1.0MB | 0.4MB | -61.3% |
| Lean.Elab.Tactic.Ext | 1.2MB | 0.5MB | -56.7% |
| Lean.Elab.Inductive | 1.3MB | 0.6MB | -56.3% |
| Lean.Elab.Declaration | 1.2MB | 0.5MB | -56.2% |
| Lean.Elab.Binders | 1.4MB | 0.8MB | -41.6% |
| Lean.Elab.MutualDef | 2.8MB | 1.7MB | -40.1% |
| Lean.Elab.Tactic.Try | 2.0MB | 1.2MB | -38.3% |
| Lean.Elab.StructInst | 2.5MB | 1.6MB | -37.3% |
| Lean.Elab.Structure | 3.6MB | 2.3MB | -35.7% |

Most commonly shared closed terms (by number of importing modules):

| Closed term | Importing modules |
|-------------|-------------------|
| `Lean.Core.instMonadCoreM___closed__0` | 175 |
| `Lean.throwUnknownConstantAt___redArg___closed__1` | 166 |
| `Init.Notation.macroRules.stx.comma_star.1___closed__*` | 156 |
| `Int.instInhabited___closed__0` | 148 |
| `Lean.Expr.getAppArgs___closed__0` | 144 |

Total: 1,466 unique closed terms shared across 6,853 import references.

### Key Source Files

- `src/Lean/Compiler/ClosedTermCache.lean` — `closedTermCacheExt`
  (`SimplePersistentEnvExtension`)
- `src/Lean/Compiler/LCNF/ExtractClosed.lean` — closed term extraction
  pass, `performExtraction` (marks terms public)
- `src/Lean/Compiler/LCNF/SimpleGroundExpr.lean` — `simpleGroundDeclExt`
  (`SimplePersistentEnvExtension`), `SimpleGroundExpr` type
- `src/Lean/Compiler/IR/EmitC.lean` — C emission handling for imported
  vs local closed terms, `emitImportedGroundValueExterns`
- `src/Lean/Compiler/IR/CompilerM.lean` — IR export filter preserving
  closed term bodies for the interpreter
- `src/Lean/Compiler/IR/EmitLLVM.lean` — LLVM visibility for public
  closed terms

## Case Study: Lean/Meta/Tactic/FunInd.c

Deep analysis of the slowest C file in the stage2 build. FunInd
implements functional induction principles for well-founded recursion.

### Overview

| Metric | Value |
|--------|-------|
| Lean source | 1,545 lines (`src/Lean/Meta/Tactic/FunInd.lean`) |
| Generated C | 84,195 lines (2.5MB) — **54x blowup** |
| Function bodies | 903 |
| GCC -O3 (actual build flags) | 31s |
| GCC -O2 | 16s |
| GCC -O1 | 9s |
| GCC -O0 | 2.6s |
| GCC -fsyntax-only | 0.2s |
| Object file sizes | -O0: 3.6MB, -O1: 2.26MB, -O2: 2.24MB, -O3: 2.28MB |

Note: **the build uses -O3**. The -O1 and -O2 object files are nearly
identical in size, and -O3 is actually slightly *larger* (inlining).
The 3.4x compile time increase from -O1 to -O3 buys nothing measurable
for generated C (it's pointer-chasing and refcounting, not compute).

### C Code Composition

By origin (mapped back to Lean source functions):

| Source | C funcs | C lines | % |
|--------|---------|---------|---|
| `buildInductionBody` (~100 lines Lean) | 82 | 14,872 | 18% |
| `foldAndCollect` (~80 lines Lean) | 79 | 8,887 | 11% |
| `deriveInductionStructural` | 33 | 5,037 | 6% |
| Specializations (external generics) | 259 | 35,985 | 44% |
| Boxed wrappers | 449 | 5,379 | 7% |
| Other | 91 | 11,792 | 14% |

By function type:

| Type | Count | Lines | Avg lines |
|------|-------|-------|-----------|
| Regular (module's own logic) | 195 | 39,697 | 204 |
| Specializations (`_spec__`, `___at___`) | 259 | 35,985 | 139 |
| Boxed wrappers (`___boxed`) | 449 | 5,379 | 12 |
| Init functions (`_init_`) | 90 | 891 | 10 |

### Function Size Distribution

| Size | Count | % of funcs | Lines | % of lines |
|------|-------|-----------|-------|-----------|
| 6-10 lines | 366 | 40.5% | 3,167 | 3.9% |
| 11-20 lines | 236 | 26.1% | 3,125 | 3.9% |
| 21-50 lines | 91 | 10.1% | 2,868 | 3.5% |
| 51-100 lines | 60 | 6.6% | 5,020 | 6.2% |
| 101-500 lines | 121 | 13.4% | 28,442 | 35.1% |
| 501-1000 lines | 15 | 1.7% | 10,863 | 13.4% |
| 1001+ lines | 14 | 1.6% | 27,576 | **34.0%** |

14 monster functions (1.6%) account for 34% of all code.

### Monster Function Anatomy (buildInductionBody, 6718 lines)

509 variables, 138 block labels, 329 gotos, 13 parameters.

Line-by-line breakdown:

| Category | Lines | % | Notes |
|----------|-------|---|-------|
| **Reference counting** | **1,939** | **28.9%** | 793 inc + 1,146 dec |
| Braces/structure | 1,255 | 18.7% | `{`, `}`, nesting |
| Variable assignments | 1,052 | 15.7% | `x_N = ...` |
| If/else statements | 411 | 6.1% | Tag checks, exclusive, etc. |
| Variable declarations | 361 | 5.4% | `lean_object* x_N;` |
| Goto statements | 329 | 4.9% | |
| Constructor get/set | 463 | 6.9% | Field access + write |
| Block labels | 138 | 2.1% | |
| Tag checks | 77 | 1.1% | Constructor tag dispatch |
| Exclusive checks | 60 | 0.9% | Reset/reuse optimization |
| Allocations | 116 | 1.7% | `lean_alloc_ctor/closure` |
| **Actual function calls** | **209** | **3.1%** | The real work |
| Returns | 54 | 0.8% | |
| Other | 253 | 3.8% | |

**Only 3% of lines are actual computation.** 29% is refcounting.

### Key Code Generation Patterns

**1. Reset/reuse ceremony (~15 lines per constructor access)**

Every `lean_ctor_get` emits an exclusive-ownership check with two
paths merged via goto. 60 instances in the monster function = ~900
lines (13% of the function). Example:

```c
x_335 = lean_ctor_get(x_331, 0);
x_336 = lean_ctor_get(x_331, 1);
x_508 = !lean_is_exclusive(x_331);
if (x_508 == 0)
{
x_333 = x_331;             // reuse the allocation
x_334 = x_508;
goto block_136;
}
else
{
lean_inc(x_335);            // can't reuse: inc fields
lean_inc(x_336);
lean_dec(x_331);            // drop the old ctor
x_333 = lean_box(0);        // no allocation to reuse
x_334 = x_508;
goto block_136;
}
block_136:
{
// ... later, either reuse x_333 or lean_alloc_ctor ...
```

The two paths carry `x_333` (reusable pointer or box(0)) and `x_334`
(the exclusive flag) through the rest of the function. Every
downstream allocation checks `x_334` to decide reuse vs alloc.

**2. Refcount cleanup cascades**

At every branch that drops variables, all live references must be
decremented. With 509 variables, these cleanup blocks are long:

```c
lean_dec(x_13);
lean_dec_ref(x_12);
lean_dec(x_11);
lean_dec_ref(x_10);
lean_dec(x_6);
lean_dec(x_5);
lean_dec(x_4);
lean_dec_ref(x_2);
```

102 such blocks (3+ consecutive decs) totaling 864 lines (13%).

**3. Monadic specialization volume**

Top specialized generics in this file:

| Generic | Specializations |
|---------|----------------|
| `Array.forIn'Unsafe.loop` | 136 |
| `WellFounded.opaqueFix` | 104 |
| `Array.mapMUnsafe.map` | 100 |
| `panic` | 46 |
| `Meta.withLocalDecl` | 32 |
| `Array.mapFinIdxM.map` | 28 |

1,030 total specializations from 58 unique generics. These are
**within-module unique** (cross-module dedup already applied). The
volume comes from each monadic call site producing a distinct type
signature.

### GCC Time Breakdown (-O3)

| Component | -O3 time | Notes |
|-----------|----------|-------|
| Top 14 functions (34% of code) | 14s | 45% of compile time |
| Remaining 889 functions (66% of code) | 17s | 55% of compile time |
| Full file | 31s | |

Top GCC passes at -O3 (`-ftime-report`):

| Pass | Wall time | Notes |
|------|-----------|-------|
| callgraph functions expansion | 31.0s (79%) | Per-function optimization |
| callgraph ipa passes | 5.7s (15%) | Interprocedural analysis |
| backwards jump threading | 3.4s (9%) | 3x more than at -O2 |
| dominator optimization | 1.6s (4%) | |
| load CSE after reload | 1.5s (4%) | Only at -O3 |
| integrated RA | 1.3s (3%) | Register allocation |
| scheduling 2 | 1.1s (3%) | |

No single pass dominates — it's the aggregate cost of running many
passes over code with many variables and complex control flow.

### Key Source Files

- `src/Lean/Meta/Tactic/FunInd.lean` — 1,545 lines of Lean source
- `src/Lean/Compiler/IR/EmitC.lean` — C emission, reset/reuse pattern
- `src/Lean/Compiler/IR/ResetReuse.lean` — Reset/reuse analysis pass
- `src/Lean/Compiler/IR/BoxedLocals.lean` — Boxed wrapper generation

## Next Directions

### Spec sharing and closed term sharing are complete

Cross-module spec duplication is reduced from ~97% to near-zero.
Cross-module closed term sharing eliminates 100% of `static` closed
declarations and 84% of static const objects. Combined effect: 26.4%
reduction in total C file size (441 MB to 325 MB).

### Cleanup cascade consolidation (C emission change)

At every early-return or error path, the generated C inlines the full
sequence of `lean_dec`/`lean_dec_ref` for all live variables. With
hundreds of variables in scope, these cleanup blocks are long and
repeated many times. In the FunInd monster function: 102 blocks of 3+
consecutive decs, totaling 864 lines (13% of the function).

The fix is to emit shared cleanup labels at function end, chained by
scope depth:

```c
// Instead of inlining 8 decs at every early return:
//   lean_dec(x_13); lean_dec_ref(x_12); lean_dec(x_11); ...
// Emit:
goto cleanup_3;

// At function end, a chain of cleanup scopes:
cleanup_3: lean_dec(x_42); lean_dec(x_41);
cleanup_2: lean_dec(x_20); lean_dec_ref(x_19);
cleanup_1: lean_dec(x_13); lean_dec_ref(x_12); lean_dec(x_11); ...
           return error;
```

This is the same pattern as C++ RAII / LLVM `landingpad` cleanup pads.
The IR already knows the live variable set at each point (it has to, to
emit the dec calls). The change is purely in `EmitC.lean` — instead of
inlining the full dec sequence at every exit, emit a goto to the
appropriate cleanup label. Multiple exits with the same live set share
the same label.

Complexity: O(exit_points × live_vars) → O(exit_points + live_vars).

Side benefit: reduces variable liveness pressure on GCC's register
allocator. Currently each inlined dec sequence keeps all the variables
being dec'd "live" until that point. With gotos to shared cleanup, GCC
can see that those variables are only live at the cleanup label.

Implementation: `src/Lean/Compiler/IR/EmitC.lean`, the functions that
emit `lean_dec` sequences at branch/return points.

### Specialization dedup / `@[nospecialize]` annotation

44% of FunInd.c is monomorphized specializations. The specializer
creates per-call-site copies of generic functions like `Array.forIn`,
`WellFounded.opaqueFix`, `Array.mapMUnsafe.map`. Within this file,
136 `forIn` specializations exist from 58 unique generics.

These specializations are *structurally* identical — the only difference
is which specific lambda lift they call. The generic loop body
(iterate array indices, call callback, check result tag) is the same in
all 136 copies. The specialized version does `x = l_specific_lambda(…)`
where the generic would do `x = lean_apply_N(closure, …)`.

Two complementary approaches:

**1. `@[nospecialize]` annotation**

A Lean-level annotation (similar to LLVM's `noinline`) that tells the
specializer "don't monomorphize this function, always use the generic
version with closure arguments." Applied to library functions like
`Array.forIn`, `Array.mapM`, `PersistentArray.forIn`, etc. This is
the simplest approach — the user/library author decides which functions
should remain generic.

Tradeoff: one indirect call per invocation (via `lean_apply`) instead
of a direct call. For MetaM-heavy code that's already doing hash map
lookups and environment queries per iteration, the cost of one extra
pointer chase is negligible. For tight numeric loops, you'd leave the
default (specialize).

**2. Post-specialization structural dedup**

After specialization, hash LCNF bodies (normalizing function names at
call positions to a placeholder), and merge structurally identical
specs into one version that takes the varying functions as closure
arguments. This is safe because it just undoes redundant work the
specializer did. It's automatic (no annotations needed) but more
complex to implement — needs structural comparison of LCNF, synthesis
of the generic version, and rewriting all call sites.

The annotation approach is simpler and gives direct user control. It
could start with the top offenders: `Array.forIn'Unsafe.loop`,
`Array.mapMUnsafe.map`, `WellFounded.opaqueFix`.

### Other opportunities

1. **TU splitting for parallelism.** The top GCC bottleneck files
   could be split into parallel chunks. Measured 1.5-2.2x wall time
   speedup with 4 chunks (see TU Splitting Experiment above).

2. **Parser module size.** Parser/Term.c and Parser/Command.c are
   dominated by parser combinators, not specs or closed terms. Their
   size comes from formatter/parenthesizer boilerplate per `syntax`
   declaration. The per-syntax overhead from the parser framework is
   the root cause.

## Open Questions

- What is the OLean size impact of exporting spec cache + closed term
  cache entries? Need to compare stage1 vs stage2 OLean sizes.
- Can the `declare!` macro in Cutsat/Proof be refactored to avoid
  generating 762 static Name objects? This is a single-module issue
  that could be fixed independently.
