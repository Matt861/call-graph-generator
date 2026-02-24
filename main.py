#!/usr/bin/env python3
"""
Generate a static Java call graph (DOT) for a project by:
  - building the project JAR(s) (Maven by default)
  - building gousiosg/java-callgraph (javacg-static)
  - running javacg-static on the produced JAR(s)
  - filtering + optionally extracting a focused subgraph
  - writing Graphviz DOT (and optionally rendering via `dot`)

Default example (logback):
  python generate_java_callgraph.py --repo https://github.com/qos-ch/logback --include-prefix ch.qos.logback --out logback.dot --render svg

Focused example (keep only nodes within N hops of a seed):
  python generate_java_callgraph.py --repo https://github.com/qos-ch/logback --include-prefix ch.qos.logback \
      --focus "ch.qos.logback.classic.Logger:" --depth 3 --direction both --out logback_logger_3hop.dot --render svg
"""

from __future__ import annotations

import argparse
import glob
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set, Tuple


# ---- Parsing javacg-static output ----
# Format (from tool source/README):
# M:<callerClass>:<callerMethod>(arglist) (<callType>)<calleeClass>:<calleeMethod>(arglist)
METHOD_LINE_RE = re.compile(
    r"^M:(?P<caller_class>[^:]+):(?P<caller_method>[^(]+)\((?P<caller_args>[^)]*)\)\s+"
    r"\((?P<call_type>[MIOSD])\)(?P<callee_class>[^:]+):(?P<callee_method>[^(]+)\((?P<callee_args>[^)]*)\)$"
)

# Class-level lines exist too: C:class1 class2  (we ignore by default)
CLASS_LINE_RE = re.compile(r"^C:(?P<src>\S+)\s+(?P<dst>\S+)$")


def eprint(*args: object) -> None:
    print(*args, file=sys.stderr)


def run(cmd: List[str], cwd: Optional[Path] = None, check: bool = True) -> subprocess.CompletedProcess:
    eprint(f"[cmd] {' '.join(cmd)}")
    print(f"CMD: {cmd}")
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=check)


def which_or_die(name: str) -> None:
    if shutil.which(name) is None:
        raise SystemExit(f"Missing required executable on PATH: {name}")


def is_git_url(s: str) -> bool:
    return s.startswith("https://") or s.startswith("http://") or s.startswith("git@") or s.endswith(".git")


def clone_or_update_repo(repo: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and (dest / ".git").exists():
        eprint(f"[info] Repo already exists, updating: {dest}")
        run(["git", "fetch", "--all", "--tags"], cwd=dest)
        run(["git", "pull", "--ff-only"], cwd=dest, check=False)
        return dest
    eprint(f"[info] Cloning {repo} -> {dest}")
    run(["git", "clone", "--depth", "1", repo, str(dest)])
    return dest


def pick_maven_command(project_dir: Path) -> List[str]:
    """
    Prefer Maven Wrapper if present (mvnw/mvnw.cmd), else mvn.
    """
    mvnw = project_dir / "mvnw"
    mvnw_cmd = project_dir / "mvnw.cmd"
    if os.name == "nt" and mvnw_cmd.exists():
        return [str(mvnw_cmd)]
    if mvnw.exists():
        # On unix-like, ensure executable bit (best-effort)
        try:
            mvnw.chmod(mvnw.stat().st_mode | 0o111)
        except Exception:
            pass
        return [str(mvnw)]
    return ["mvn.cmd"]


def build_maven_project(project_dir: Path, extra_args: List[str]) -> None:
    mvn_cmd = pick_maven_command(project_dir)
    cmd = mvn_cmd + ["-DskipTests", "package"] + extra_args
    run(cmd, cwd=project_dir)


def find_project_jars(project_dir: Path, jar_globs: List[str]) -> List[Path]:
    """
    Finds JARs under the project directory. Defaults to **/target/*.jar,
    excluding sources/javadoc/tests/original and other common non-runtime jars.
    """
    jars: List[Path] = []

    patterns = jar_globs or ["**/target/*.jar"]
    for pat in patterns:
        for p in project_dir.glob(pat):
            if not p.is_file():
                continue
            name = p.name.lower()
            if name.endswith(".jar"):
                # exclude common non-interesting jars
                if any(x in name for x in ["-sources", "-javadoc", "-tests", "test-", "original-", "shaded-", "with-dependencies"]):
                    # keep "with-dependencies" if you want; default excludes because it can explode graph size
                    continue
                jars.append(p)

    # de-dupe and stable sort
    jars = sorted(list({j.resolve() for j in jars}))
    return jars


def patch_java_callgraph(callgraph_dir: Path) -> None:
    # --- Patch 1: Windows assembly descriptor outputDirectory="/" ---
    for fname in ("assembly-st.xml", "assembly-dyn.xml"):
        p = callgraph_dir / fname
        if not p.exists():
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        txt2 = re.sub(
            r"<outputDirectory>\s*/\s*</outputDirectory>",
            r"<outputDirectory>${file.separator}</outputDirectory>",
            txt,
            count=1
        )
        if txt2 != txt:
            p.write_text(txt2, encoding="utf-8")

    # --- Patch 2: invokedynamic bootstrap args bounds check (fixes your AIOOBE) ---
    dcm = (callgraph_dir / "src" / "main" / "java" / "gr" / "gousiosg" /
           "javacg" / "stat" / "DynamicCallManager.java")
    if not dcm.exists():
        raise SystemExit(f"DynamicCallManager.java not found at: {dcm}")

    txt = dcm.read_text(encoding="utf-8", errors="ignore")

    # Match regardless of whitespace / formatting:
    pat = re.compile(
        r"int\s+calledIndex\s*=\s*bootMethod\.getBootstrapArguments\(\)\s*"
        r"\[\s*CALL_HANDLE_INDEX_ARGUMENT\s*\]\s*;"
    )

    if not pat.search(txt):
        # Hard fail so you don't think it's patched when it isn't
        raise SystemExit(
            "Patch did not apply: could not find "
            "'bootMethod.getBootstrapArguments()[CALL_HANDLE_INDEX_ARGUMENT]' in DynamicCallManager.java"
        )

    replacement = (
        "int[] bargs = bootMethod.getBootstrapArguments(); "
        "if (bargs == null || bargs.length <= CALL_HANDLE_INDEX_ARGUMENT) { continue; } "
        "int calledIndex = bargs[CALL_HANDLE_INDEX_ARGUMENT];"
    )

    txt2 = pat.sub(replacement, txt, count=1)
    dcm.write_text(txt2, encoding="utf-8")


def build_java_callgraph(tool_dir: Path) -> Path:
    mvn_cmd = pick_maven_command(tool_dir)

    # Force clean rebuild
    shutil.rmtree(tool_dir / "target", ignore_errors=True)
    run(mvn_cmd + ["-DskipTests", "clean", "install"], cwd=tool_dir)

    candidates = sorted(tool_dir.glob("target/javacg-*-static.jar"))
    if not candidates:
        raise SystemExit(f"Could not find javacg-*-static.jar in {tool_dir / 'target'}")
    return candidates[-1]


def normalize_node(class_name: str, method_name: str, args: str, strip_args: bool) -> str:
    if strip_args:
        return f"{class_name}:{method_name}()"
    return f"{class_name}:{method_name}({args})"


def should_keep_edge(
    caller: str,
    callee: str,
    include_prefixes: List[str],
    exclude_prefixes: List[str],
    edge_scope: str,
) -> bool:
    """
    edge_scope:
      - internal: keep only edges where BOTH endpoints match include_prefixes (if provided)
      - outward: keep edges where caller matches include_prefixes (if provided), callee can be anything
      - all: keep everything (subject to excludes)
    """
    def matches_any_prefix(s: str, prefixes: List[str]) -> bool:
        return any(s.startswith(p) for p in prefixes)

    # Exclude always wins
    if exclude_prefixes and (matches_any_prefix(caller, exclude_prefixes) or matches_any_prefix(callee, exclude_prefixes)):
        return False

    if not include_prefixes:
        return True  # no include filter at all

    caller_in = matches_any_prefix(caller, include_prefixes)
    callee_in = matches_any_prefix(callee, include_prefixes)

    if edge_scope == "internal":
        return caller_in and callee_in
    if edge_scope == "outward":
        return caller_in
    return True  # all


def bfs_subgraph(
    edges: List[Tuple[str, str, str]],
    seeds: Set[str],
    depth: int,
    direction: str,
    max_nodes: int,
) -> List[Tuple[str, str, str]]:
    """
    Extract subgraph within N hops of seed nodes.
    direction: out | in | both
    """
    if depth <= 0 or not seeds:
        return edges

    out_adj: Dict[str, Set[str]] = {}
    in_adj: Dict[str, Set[str]] = {}
    for u, v, _t in edges:
        out_adj.setdefault(u, set()).add(v)
        in_adj.setdefault(v, set()).add(u)

    visited: Set[str] = set(seeds)
    frontier: Set[str] = set(seeds)

    for _ in range(depth):
        nxt: Set[str] = set()
        for n in frontier:
            if direction in ("out", "both"):
                nxt |= out_adj.get(n, set())
            if direction in ("in", "both"):
                nxt |= in_adj.get(n, set())
        nxt -= visited
        if not nxt:
            break
        # cap to avoid runaway
        if max_nodes > 0 and (len(visited) + len(nxt)) > max_nodes:
            remaining = max_nodes - len(visited)
            if remaining <= 0:
                break
            # deterministic subset
            nxt = set(sorted(nxt)[:remaining])
        visited |= nxt
        frontier = nxt

    kept = []
    for u, v, t in edges:
        if u in visited and v in visited:
            kept.append((u, v, t))
    return kept


def dot_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def write_dot(edges: List[Tuple[str, str, str]], out_path: Path, graph_name: str = "callgraph") -> None:
    nodes: Set[str] = set()
    for u, v, _t in edges:
        nodes.add(u)
        nodes.add(v)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        f.write(f'digraph "{dot_escape(graph_name)}" {{\n')
        f.write("  rankdir=LR;\n")
        f.write("  node [shape=box, fontsize=10];\n")
        # nodes (optional explicit decl; helps some renderers)
        for n in sorted(nodes):
            f.write(f'  "{dot_escape(n)}";\n')
        # edges with call-type label
        for u, v, t in edges:
            f.write(f'  "{dot_escape(u)}" -> "{dot_escape(v)}" [label="{dot_escape(t)}"];\n')
        f.write("}\n")


def render_dot(dot_path: Path, fmt: str) -> Path:
    which_or_die("dot")
    out_path = dot_path.with_suffix(f".{fmt}")
    run(["dot", f"-T{fmt}", str(dot_path), "-o", str(out_path)])
    return out_path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True,
                    help="Git URL or local path to project (e.g. https://github.com/qos-ch/logback)")
    ap.add_argument("--workdir", default="callgraph_work", help="Working directory")
    ap.add_argument("--build", choices=["maven", "none"], default="maven",
                    help="How to build the project JARs")
    ap.add_argument("--mvn-args", nargs=argparse.REMAINDER, default=[],
                    help="Extra args passed to Maven.  MUST be last in the command.")
    ap.add_argument("--jar-glob", action="append", default=[],
                    help="Glob(s) (relative to project root) to select JARs. Repeatable. Default: **/target/*.jar")
    ap.add_argument("--include-prefix", action="append", default=[],
                    help="Keep edges based on prefix match. Repeatable (e.g. ch.qos.logback)")
    ap.add_argument("--exclude-prefix", action="append", default=["java.", "javax.", "jdk.", "sun.", "com.sun."],
                    help="Exclude nodes by prefix. Repeatable.")
    ap.add_argument("--edge-scope", choices=["internal", "outward", "all"], default="outward",
                    help="If include-prefix is set: internal=both ends must match; outward=caller must match; all=ignore include for edges")
    ap.add_argument("--strip-args", action="store_true",
                    help="Collapse signatures by removing argument lists (reduces node explosion)")
    ap.add_argument("--focus", action="append", default=[],
                    help="Seed substring(s) to focus subgraph (matches node labels). Repeatable.")
    ap.add_argument("--depth", type=int, default=0,
                    help="If focus is set: keep nodes within N hops of the seeds")
    ap.add_argument("--direction", choices=["out", "in", "both"], default="both",
                    help="Traversal direction for focused subgraph")
    ap.add_argument("--max-nodes", type=int, default=5000,
                    help="Cap nodes during BFS focus extraction (0 disables cap)")
    ap.add_argument("--max-edges", type=int, default=0,
                    help="Cap edges kept after filtering (0 disables cap)")
    ap.add_argument("--out", default="callgraph.dot", help="Output DOT path")
    ap.add_argument("--render", choices=["none", "svg", "png"], default="none",
                    help="If set, render via Graphviz `dot`")
    args = ap.parse_args()

    which_or_die("git")
    which_or_die("java")

    workdir = Path(args.workdir).resolve()
    tools_dir = workdir / "tools"
    projects_dir = workdir / "projects"
    tools_dir.mkdir(parents=True, exist_ok=True)
    projects_dir.mkdir(parents=True, exist_ok=True)

    # --- Acquire project ---
    if is_git_url(args.repo):
        proj_name = Path(args.repo.rstrip("/").split("/")[-1]).stem
        project_dir = projects_dir / proj_name
        clone_or_update_repo(args.repo, project_dir)
    else:
        project_dir = Path(args.repo).resolve()
        if not project_dir.exists():
            raise SystemExit(f"Project path does not exist: {project_dir}")


    # --- Build project ---
    if args.build == "maven":
        which_or_die("mvn")  # wrapper might still call mvn internally, but at least catch early
        build_maven_project(project_dir, args.mvn_args)
    else:
        eprint("[warn] Skipping project build (--build none). Ensure JARs already exist.")

    jars = find_project_jars(project_dir, args.jar_glob)
    if not jars:
        raise SystemExit(
            "No project JARs found. Try:\n"
            "  - building the project\n"
            "  - passing --jar-glob (e.g. --jar-glob 'logback-core/target/*.jar')\n"
            "  - or disabling exclusions in the script."
        )

    eprint(f"[info] Found {len(jars)} JAR(s) to analyze.")
    for j in jars[:10]:
        eprint(f"  - {j}")
    if len(jars) > 10:
        eprint(f"  ... (+{len(jars) - 10} more)")

    # --- Acquire/build java-callgraph tool ---
    callgraph_repo = "https://github.com/gousiosg/java-callgraph"
    callgraph_dir = tools_dir / "java-callgraph"
    clone_or_update_repo(callgraph_repo, callgraph_dir)
    patch_java_callgraph(callgraph_dir)
    static_jar = build_java_callgraph(callgraph_dir)
    eprint(f"[info] Using javacg-static: {static_jar}")

    # --- Run javacg-static and parse streaming output ---
    cmd = ["java", "-jar", str(static_jar)] + [str(j) for j in jars]
    eprint("[info] Running javacg-static (this can be big on large projects)...")

    edges: List[Tuple[str, str, str]] = []
    seen_edges: Set[Tuple[str, str, str]] = set()

    proc = subprocess.Popen(cmd, cwd=str(project_dir), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue

        m = METHOD_LINE_RE.match(line)
        if not m:
            # ignore C: lines and anything else
            continue

        caller = normalize_node(m["caller_class"], m["caller_method"], m["caller_args"], args.strip_args)
        callee = normalize_node(m["callee_class"], m["callee_method"], m["callee_args"], args.strip_args)
        call_type = m["call_type"]

        if not should_keep_edge(caller, callee, args.include_prefix, args.exclude_prefix, args.edge_scope):
            continue

        tup = (caller, callee, call_type)
        if tup in seen_edges:
            continue
        seen_edges.add(tup)
        edges.append(tup)

        if args.max_edges > 0 and len(edges) >= args.max_edges:
            eprint(f"[warn] Reached --max-edges={args.max_edges}; stopping early.")
            break

    stdout_rc = proc.wait()
    if stdout_rc != 0:
        err = proc.stderr.read() if proc.stderr else ""
        eprint(err.strip())
        raise SystemExit(f"javacg-static failed with exit code {stdout_rc}")

    eprint(f"[info] Parsed {len(edges)} unique method-call edges after filtering.")

    # --- Focus / subgraph extraction ---
    if args.focus:
        seeds: Set[str] = set()
        for u, v, _t in edges:
            if any(f in u for f in args.focus):
                seeds.add(u)
            if any(f in v for f in args.focus):
                seeds.add(v)

        eprint(f"[info] Focus seeds matched: {len(seeds)} node(s)")
        edges = bfs_subgraph(edges, seeds, args.depth, args.direction, args.max_nodes)
        eprint(f"[info] After focus extraction: {len(edges)} edge(s)")

    out_path = Path(args.out).resolve()
    write_dot(edges, out_path, graph_name=project_dir.name)
    eprint(f"[info] Wrote DOT: {out_path}")

    if args.render != "none":
        rendered = render_dot(out_path, args.render)
        eprint(f"[info] Rendered: {rendered}")


if __name__ == "__main__":
    main()