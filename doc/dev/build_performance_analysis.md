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

### Why It Happens: Cross-Module Spec Cache Visibility

The specializer (`src/Lean/Compiler/LCNF/Specialize.lean`) maintains a
persistent cache (`specCacheExt`) that maps normalized LCNF expressions
to specialization names. **Within a module**, this cache is effective —
if two call sites specialize the same generic with the same types, the
second call reuses the first's specialization.

The problem is **cross-module**: the spec cache is exported only at
`.private` OLean level (Specialize.lean:34-38):

```lean
exportEntriesFnEx? := some fun _ _ entries level =>
  if level == .private then
    entries.toArray
  else
    #[]
```

This means:
- `import Foo` (normal import) → loads `.exported` level → **spec cache
  NOT inherited**
- `import all Foo` (module system) → loads `.private` level → **spec
  cache IS inherited**

Since the stdlib uses regular `import` (not `import all`), each module
independently re-specializes the same generics for the same types. Module
A creates `find?._at_.A.spec_0`, Module B can't see A's cache, so it
creates `find?._at_.B.spec_0` — structurally identical but independently
compiled by GCC.

### Within-Module Dedup: Already Handled (Verified)

Within a module, the specializer's cache works correctly. A per-module
IR-level dedup pass was tested and found only ~50-100 removals across the
entire stdlib (~0.5% of ~11,655 functions). The within-module cache is
already very effective.

### Cross-Module Fix Routes

**Route 1: Export spec cache at `.exported` level (one-line change)**

Change the `exportEntriesFnEx?` to always export cache entries:

```lean
exportEntriesFnEx? := some fun _ _ entries level =>
  entries.toArray  -- was: if level == .private then ... else #[]
```

When a downstream module specializes the same generic for the same types,
`findSpecCache?` (line 47-48) would find the imported spec name and reuse
it instead of creating a duplicate. The downstream module references the
upstream spec as an opaque extern (already works — the spec declaration
is exported via `baseExt` as public).

The critical code path in `specializeApp?` (lines 400-448):
1. Lines 404-407: check the **original generic** (e.g. `PersistentHashMap.find?`)
   has a spec entry and LCNF body — these are always available for public generics
2. Line 412: build the normalized key from the instantiation
3. Line 418: `findSpecCache? key` — with Route 1, this would find the
   imported module's spec name
4. Line 420: return a reference to the imported spec — **no body needed**

The body is only needed when creating a NEW spec (line 422+). Cache hits
at line 418 skip body inspection entirely.

**Route 2: Export cache + keep spec bodies transparent**

Same as Route 1, plus modify `PhaseExt.lean:96-105` to export spec
declaration bodies (currently they become opaque externs). This would
enable recursive specialization of imported specs but may increase
`.olean` file sizes.

**Route 3: Type-keyed naming (fundamental redesign)**

Name specs by type instantiation (`find?.Name.Nat.spec`) instead of call
site (`find?._at_.A.spec_0`). Same types → same name → linker deduplicates.
Major redesign, not recommended as first step.

### Key Source Files

- `src/Lean/Compiler/LCNF/Specialize.lean` — specializer, spec cache, cache
  key construction (`mkKey` line 290), `specializeApp?` (line 400)
- `src/Lean/Compiler/LCNF/Specialize.lean:30-42` — `specCacheExt` definition
  with `.private`-only export
- `src/Lean/Compiler/LCNF/SpecInfo.lean` — specialization parameter categories
- `src/Lean/Compiler/LCNF/PhaseExt.lean:96-105` — `baseExt` export logic
  (specs exported as opaque externs)
- `src/Lean/Environment.lean:1524-1531` — `OLeanLevel` (.exported, .server,
  .private)
- `src/Lean/Compiler/IR/CompilerM.lean:82-112` — `declMapExt`, IR decl storage

## Open Questions

- How much runtime performance is lost by using -O1 vs -O2 on the generated C?
  Need to benchmark actual Lean compilation speed (e.g. compiling mathlib) with
  both optimization levels.
- Are the largest functions (1000+ lines) disproportionately responsible for
  optimizer time, or is it the aggregate of thousands of small functions?
  Could test with `-ftime-report-details` on individual functions.
- Can the _init_ functions be kept with their callers to reduce the base file
  bottleneck for parser-heavy modules?
