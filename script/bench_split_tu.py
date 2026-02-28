#!/usr/bin/env python3
"""
Benchmark the effect of splitting large generated C translation units.

Takes a Lean-generated .c file, splits it into N+1 files (1 base + N chunks),
compiles them, and compares total time vs compiling the original single file.

Usage:
    python3 script/bench_split_tu.py <file.c> --include-dir <dir> [--splits 2,4,8] [--jobs N]
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import time


def parse_c_file(path):
    """Parse a Lean-generated .c file into structured sections.

    Returns dict with:
      header: list of header lines (#include, pragmas, extern "C")
      decl_lines: list of (line, category) where category is one of:
        'forward_decl', 'extern_decl', 'ground_term', 'pointer_alias',
        'mutable_global', 'other_decl'
      functions: list of (name, is_init, is_export, lines)
      init_functions: list of (content_str, lines) for module init functions
      footer: list of footer lines
    """
    with open(path) as f:
        lines = f.readlines()

    header = []
    decl_lines = []      # (line_text, category)
    functions = []
    init_functions = []
    footer = []

    i = 0

    # 1. Parse header (up to and including #ifdef __cplusplus / extern "C" { / #endif)
    while i < len(lines):
        header.append(lines[i])
        if lines[i].strip() == 'extern "C" {':
            i += 1
            if i < len(lines) and lines[i].strip() == '#endif':
                header.append(lines[i])
                i += 1
            break
        i += 1

    def is_func_def_start(idx):
        """Check if line starts a function definition (signature ending with {)."""
        line = lines[idx].rstrip()
        if line.endswith(';') or '{' not in line:
            return False
        if (line.startswith('LEAN_EXPORT') or
            line.startswith('static lean_object') or
            line.startswith('static uint') or
            line.startswith('static size_t') or
            line.startswith('static double') or
            line.startswith('static bool')):
            return line.endswith('{')
        return False

    # 2. Parse declarations section (everything before first function body)
    while i < len(lines):
        if is_func_def_start(i):
            break

        line = lines[i]
        stripped = line.strip()

        if stripped.startswith('static const lean_string_object') or \
           stripped.startswith('static const lean_ctor_object') or \
           stripped.startswith('static const lean_closure_object') or \
           stripped.startswith('static const lean_array_object') or \
           stripped.startswith('static const lean_thunk_object'):
            decl_lines.append((line, 'ground_term'))
        elif stripped.startswith('static const lean_object*'):
            decl_lines.append((line, 'pointer_alias'))
        elif stripped.startswith('static lean_once_cell_t') or \
             stripped.startswith('static lean_object*') or \
             stripped.startswith('static uint64_t') or \
             stripped.startswith('static size_t') or \
             stripped.startswith('static uint8_t') or \
             stripped.startswith('static uint16_t') or \
             stripped.startswith('static uint32_t') or \
             stripped.startswith('static double'):
            decl_lines.append((line, 'mutable_global'))
        elif stripped.startswith('LEAN_EXPORT') and '=' in stripped and stripped.endswith(';'):
            # LEAN_EXPORT const lean_object* l_name = (const lean_object*)&l_value;
            decl_lines.append((line, 'export_alias'))
        elif stripped.startswith('LEAN_EXPORT') and '(' not in stripped and stripped.endswith(';'):
            # LEAN_EXPORT lean_object* l_name; — global variable (tentative definition)
            decl_lines.append((line, 'export_global'))
        elif stripped.startswith('LEAN_EXPORT'):
            decl_lines.append((line, 'forward_decl'))
        elif stripped == '' or stripped.startswith('//') or stripped.startswith('#'):
            decl_lines.append((line, 'other_decl'))
        else:
            decl_lines.append((line, 'extern_decl'))
        i += 1

    # 3. Parse function bodies and init functions
    while i < len(lines):
        stripped = lines[i].strip()

        # Check for footer
        if stripped == '#ifdef __cplusplus':
            while i < len(lines):
                footer.append(lines[i])
                i += 1
            break

        # Check for module init functions (static bool _G_*_initialized)
        if stripped.startswith('static bool _G_'):
            func_lines = [lines[i]]
            i += 1
            if i < len(lines):
                func_lines.append(lines[i])
                depth = lines[i].count('{') - lines[i].count('}')
                i += 1
                while i < len(lines) and depth > 0:
                    func_lines.append(lines[i])
                    depth += lines[i].count('{') - lines[i].count('}')
                    i += 1
                init_functions.append((''.join(func_lines), func_lines))
            continue

        # Check for function definition
        if is_func_def_start(i):
            func_lines = [lines[i]]
            name_match = re.search(r'\b(l_\S+|_init_\S+)\s*\(', lines[i])
            name = name_match.group(1) if name_match else f"unknown_{i}"
            is_init = '_init_' in name and lines[i].startswith('static')
            is_export = lines[i].startswith('LEAN_EXPORT')
            depth = lines[i].count('{') - lines[i].count('}')
            i += 1
            while i < len(lines) and depth > 0:
                func_lines.append(lines[i])
                depth += lines[i].count('{') - lines[i].count('}')
                i += 1
            functions.append((name, is_init, is_export, func_lines))
            continue

        # Skip blank lines between functions
        i += 1

    return {
        'header': header,
        'decl_lines': decl_lines,
        'functions': functions,
        'init_functions': init_functions,
        'footer': footer,
    }


def generate_base_decls(decl_lines):
    """Generate declaration section for the base file.

    Ground terms stay static const. Pointer aliases and mutable globals
    become non-static so chunk files can reference them.
    """
    out = []
    for line, cat in decl_lines:
        if cat == 'pointer_alias':
            # static const lean_object* -> const lean_object* (non-static)
            out.append(line.replace('static ', '', 1))
        elif cat == 'mutable_global':
            # static lean_object* -> lean_object* (non-static)
            out.append(line.replace('static ', '', 1))
        elif cat in ('export_alias', 'export_global'):
            # Keep as-is in base file
            out.append(line)
        else:
            # ground_term, forward_decl, extern_decl, other_decl: keep as-is
            out.append(line)
    return out


def generate_chunk_decls(decl_lines):
    """Generate declaration section for chunk files.

    Ground terms are omitted (only referenced via pointer aliases).
    Pointer aliases and mutable globals become extern declarations.
    Forward and extern declarations stay as-is.
    """
    out = []
    for line, cat in decl_lines:
        if cat == 'ground_term':
            # Omit - chunks don't need the actual ground term values
            continue
        elif cat == 'pointer_alias':
            # static const lean_object* l_name = (const lean_object*)&l_value;
            # -> extern const lean_object* l_name;
            new_line = line.replace('static ', '', 1)
            eq_pos = new_line.find(' = ')
            if eq_pos >= 0:
                new_line = new_line[:eq_pos] + ';\n'
            out.append('extern ' + new_line)
        elif cat == 'mutable_global':
            # static lean_once_cell_t NAME = INIT; -> extern lean_once_cell_t NAME;
            new_line = line.replace('static ', '', 1)
            eq_pos = new_line.find(' = ')
            if eq_pos >= 0:
                new_line = new_line[:eq_pos] + ';\n'
            out.append('extern ' + new_line)
        elif cat == 'export_alias':
            # LEAN_EXPORT const lean_object* l_name = &l_value;
            # -> extern const lean_object* l_name;
            new_line = line.replace('LEAN_EXPORT ', '', 1)
            eq_pos = new_line.find(' = ')
            if eq_pos >= 0:
                new_line = new_line[:eq_pos] + ';\n'
            out.append('extern ' + new_line)
        elif cat == 'export_global':
            # LEAN_EXPORT lean_object* l_name; -> extern lean_object* l_name;
            out.append(line.replace('LEAN_EXPORT ', 'extern ', 1))
        else:
            # forward_decl, extern_decl, other_decl: keep as-is
            out.append(line)
    return out


def make_init_func_non_static(func_lines):
    """Make a static _init_ function non-static."""
    result = []
    for line in func_lines:
        if line.startswith('static '):
            result.append(line.replace('static ', 'LEAN_EXPORT ', 1))
        else:
            result.append(line)
    return result


def get_init_func_forward_decl(func_lines):
    """Extract a forward declaration from an _init_ function definition."""
    sig_line = func_lines[0]
    sig_line = sig_line.replace('static ', 'LEAN_EXPORT ', 1)
    brace_pos = sig_line.rfind('{')
    if brace_pos >= 0:
        sig_line = sig_line[:brace_pos].rstrip()
    paren_end = sig_line.rfind(')')
    if paren_end >= 0:
        return sig_line[:paren_end + 1] + ';\n'
    return sig_line.rstrip() + ';\n'


def generate_base_file(parsed, init_forward_decls):
    """Generate the base file: globals, ground terms, _init_ functions, module init."""
    out = []
    out.extend(parsed['header'])
    out.extend(generate_base_decls(parsed['decl_lines']))

    # Forward declarations for _init_ functions (promoted from static)
    out.extend(init_forward_decls)

    # _init_ function bodies (made non-static)
    for name, is_init, is_export, func_lines in parsed['functions']:
        if is_init:
            out.extend(make_init_func_non_static(func_lines))

    # Module init functions
    for _, func_lines in parsed['init_functions']:
        out.extend(func_lines)

    out.extend(parsed['footer'])
    return ''.join(out)


def generate_chunk_file(parsed, chunk_functions, init_forward_decls):
    """Generate a chunk file with a subset of LEAN_EXPORT function bodies."""
    out = []
    out.extend(parsed['header'])
    out.extend(generate_chunk_decls(parsed['decl_lines']))

    # Forward declarations for _init_ functions
    out.extend(init_forward_decls)

    # Function bodies for this chunk
    for name, is_init, is_export, func_lines in chunk_functions:
        out.extend(func_lines)

    out.extend(parsed['footer'])
    return ''.join(out)


def split_file(input_path, n_splits, output_dir):
    """Split a .c file into base + N chunk files. Returns list of output paths."""
    parsed = parse_c_file(input_path)

    export_funcs = [(n, ii, ie, fl) for n, ii, ie, fl in parsed['functions'] if not ii]
    init_funcs = [(n, ii, ie, fl) for n, ii, ie, fl in parsed['functions'] if ii]

    n_ground = sum(1 for _, c in parsed['decl_lines'] if c == 'ground_term')
    n_alias = sum(1 for _, c in parsed['decl_lines'] if c == 'pointer_alias')
    n_global = sum(1 for _, c in parsed['decl_lines'] if c == 'mutable_global')

    print(f"  Parsed: {len(export_funcs)} export functions, {len(init_funcs)} _init_ functions, "
          f"{len(parsed['init_functions'])} module init functions")
    print(f"  Ground terms: {n_ground}, Pointer aliases: {n_alias}, "
          f"Mutable globals: {n_global}")

    # Forward declarations for _init_ functions
    init_forward_decls = []
    for name, is_init, is_export, func_lines in init_funcs:
        init_forward_decls.append(get_init_func_forward_decl(func_lines))

    # Split export functions into N chunks
    chunk_size = max(1, len(export_funcs) // n_splits)
    chunks = []
    for i in range(n_splits):
        start = i * chunk_size
        end = len(export_funcs) if i == n_splits - 1 else start + chunk_size
        chunks.append(export_funcs[start:end])

    basename = os.path.splitext(os.path.basename(input_path))[0]
    output_files = []

    base_path = os.path.join(output_dir, f"{basename}_base.c")
    with open(base_path, 'w') as f:
        f.write(generate_base_file(parsed, init_forward_decls))
    output_files.append(base_path)

    for i, chunk in enumerate(chunks):
        chunk_path = os.path.join(output_dir, f"{basename}_chunk{i}.c")
        with open(chunk_path, 'w') as f:
            f.write(generate_chunk_file(parsed, chunk, init_forward_decls))
        output_files.append(chunk_path)

    return output_files


def time_compile(c_file, include_dir, opt_level='-O2'):
    """Compile a .c file, return (user_time_seconds, o_file_path) or (None, None) on error."""
    o_file = c_file.replace('.c', '.o')
    cmd = ['/usr/bin/time', '-f', '%U', 'gcc', opt_level, '-c',
           f'-I{include_dir}', c_file, '-o', o_file]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        # time itself exits with child's code; check for compile errors
        stderr_lines = result.stderr.strip().split('\n')
        # Last line from /usr/bin/time is the time; everything before is gcc stderr
        if len(stderr_lines) > 1:
            print(f"  COMPILE ERROR: {os.path.basename(c_file)}")
            print('\n'.join(stderr_lines[:-1])[:500])
            return None, None
    try:
        user_time = float(result.stderr.strip().split('\n')[-1])
    except (ValueError, IndexError):
        user_time = None
    return user_time, o_file


def compile_parallel_wall(c_files, include_dir, jobs, opt_level='-O2'):
    """Compile files in parallel, return wall-clock time."""
    makefile_dir = os.path.dirname(c_files[0])
    makefile_path = os.path.join(makefile_dir, 'Makefile')
    o_files = [f.replace('.c', '.o') for f in c_files]

    abs_include = os.path.abspath(include_dir)
    with open(makefile_path, 'w') as f:
        f.write(f'CC = gcc\nCFLAGS = {opt_level} -I{abs_include}\n')
        f.write(f'all: {" ".join(os.path.basename(o) for o in o_files)}\n')
        for c, o in zip(c_files, o_files):
            f.write(f'{os.path.basename(o)}: {os.path.basename(c)}\n\t$(CC) $(CFLAGS) -c $< -o $@\n')

    # Clean existing .o files
    for o in o_files:
        if os.path.exists(o):
            os.unlink(o)

    start = time.monotonic()
    result = subprocess.run(
        ['make', '-j', str(jobs), '-f', makefile_path],
        capture_output=True, text=True, cwd=makefile_dir
    )
    wall = time.monotonic() - start

    if result.returncode != 0:
        print(f"  PARALLEL COMPILE ERROR:")
        print(result.stderr[:500])
        return None
    return wall


def check_symbols(original_o, split_o_files, output_dir):
    """Verify split .o files contain all original exported symbols."""
    merged_o = os.path.join(output_dir, 'merged.o')
    cmd = ['ld', '-r', '-o', merged_o] + split_o_files
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"  LD -r ERROR: {result.stderr[:300]}")
        return False

    def get_defined_symbols(o_file):
        result = subprocess.run(['nm', '-g', '--defined-only', o_file],
                                capture_output=True, text=True)
        syms = set()
        for line in result.stdout.strip().split('\n'):
            parts = line.split()
            if len(parts) >= 3:
                syms.add(parts[2])
        return syms

    orig_syms = get_defined_symbols(original_o)
    merged_syms = get_defined_symbols(merged_o)

    missing = orig_syms - merged_syms
    extra = merged_syms - orig_syms

    if missing:
        print(f"  MISSING {len(missing)} symbols:")
        for n in sorted(missing)[:5]:
            print(f"    {n}")
        return False

    print(f"  Symbols: OK ({len(orig_syms)} original, +{len(extra)} extra from _init_ promotion)")
    return True


def benchmark_file(c_file, include_dir, splits_list, jobs):
    """Run the full benchmark on one .c file."""
    basename = os.path.basename(c_file)
    file_size = os.path.getsize(c_file)
    line_count = sum(1 for _ in open(c_file))

    print(f"\n{'='*70}")
    print(f"Benchmarking: {basename} ({file_size/1e6:.1f}MB, {line_count} lines)")
    print(f"{'='*70}")

    # Baseline
    print(f"\n--- Baseline (single file, -O2) ---")
    baseline_user, orig_o = time_compile(c_file, include_dir)
    if baseline_user is None:
        print("  Baseline compilation failed!")
        return
    print(f"  User time: {baseline_user:.1f}s")

    for n in splits_list:
        print(f"\n--- Split into {n} chunks ---")
        with tempfile.TemporaryDirectory(prefix=f'lean_split_{n}_') as tmpdir:
            split_files = split_file(c_file, n, tmpdir)
            for sf in split_files:
                sz = os.path.getsize(sf) / 1e6
                lc = sum(1 for _ in open(sf))
                print(f"    {os.path.basename(sf)}: {sz:.1f}MB, {lc} lines")

            # Sequential compilation (total CPU time)
            print(f"\n  Sequential (-j1):")
            total_user = 0
            o_files = []
            failed = False
            for sf in split_files:
                u, o = time_compile(sf, include_dir)
                if u is None:
                    failed = True
                    break
                total_user += u
                o_files.append(o)
                print(f"    {os.path.basename(sf)}: {u:.1f}s")

            if failed:
                continue

            print(f"  Total CPU: {total_user:.1f}s (baseline: {baseline_user:.1f}s, "
                  f"ratio: {total_user/baseline_user:.2f}x)")

            # Symbol check
            check_symbols(orig_o, o_files, tmpdir)

            # Parallel compilation (wall time)
            if jobs > 1:
                print(f"\n  Parallel (-j{jobs}):")
                par_wall = compile_parallel_wall(split_files, include_dir, jobs)
                if par_wall is not None:
                    print(f"  Wall time: {par_wall:.1f}s (baseline: {baseline_user:.1f}s, "
                          f"speedup: {baseline_user/par_wall:.2f}x)")


def main():
    parser = argparse.ArgumentParser(description='Benchmark C TU splitting for Lean')
    parser.add_argument('files', nargs='+', help='Generated .c files to benchmark')
    parser.add_argument('--include-dir', required=True, help='Lean include directory')
    parser.add_argument('--splits', default='2,4,8', help='Comma-separated split counts')
    parser.add_argument('--jobs', type=int, default=os.cpu_count() or 4,
                        help='Parallel job count (default: nproc)')
    args = parser.parse_args()

    splits_list = [int(x) for x in args.splits.split(',')]

    if not os.path.isdir(args.include_dir):
        print(f"Error: include dir not found: {args.include_dir}")
        sys.exit(1)

    for f in args.files:
        if not os.path.isfile(f):
            print(f"Error: file not found: {f}")
            continue
        benchmark_file(f, args.include_dir, splits_list, args.jobs)


if __name__ == '__main__':
    main()
