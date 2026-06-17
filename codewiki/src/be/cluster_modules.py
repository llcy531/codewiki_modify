from typing import List, Dict, Any, Callable
from collections import defaultdict
import logging
import os
import ast
import time
logger = logging.getLogger(__name__)

from codewiki.src.be.dependency_analyzer.models.core import Node
from codewiki.src.be.llm_services import call_llm
from codewiki.src.be.utils import count_tokens
from codewiki.src.config import MAX_TOKEN_PER_MODULE, MAX_CLUSTER_PROMPT_TOKENS, Config
from codewiki.src.be.prompt_template import format_cluster_prompt, COMPONENT_SUMMARY_PROMPT


def format_potential_core_components(leaf_nodes: List[str], components: Dict[str, Node]) -> tuple[str, str]:
    valid_leaf_nodes = []
    for leaf_node in leaf_nodes:
        if leaf_node in components:
            valid_leaf_nodes.append(leaf_node)
        else:
            logger.warning(f"Skipping invalid leaf node '{leaf_node}' - not found in components")
    
    leaf_nodes_by_file = defaultdict(list)
    for leaf_node in valid_leaf_nodes:
        leaf_nodes_by_file[components[leaf_node].relative_path].append(leaf_node)

    potential_core_components = ""
    potential_core_components_with_code = ""
    for file, leaf_nodes in dict(sorted(leaf_nodes_by_file.items())).items():
        potential_core_components += f"# {file}\n"
        potential_core_components_with_code += f"# {file}\n"
        for leaf_node in leaf_nodes:
            potential_core_components += f"\t{leaf_node}\n"
            potential_core_components_with_code += f"\t{leaf_node}\n"
            potential_core_components_with_code += f"{components[leaf_node].source_code}\n"

    return potential_core_components, potential_core_components_with_code


def format_components_with_summaries(
    leaf_nodes: List[str],
    components: Dict[str, Node],
    component_summaries: dict[str, str],
) -> str:
    leaf_nodes_by_file = defaultdict(list)
    for leaf_node in leaf_nodes:
        if leaf_node in components:
            leaf_nodes_by_file[components[leaf_node].relative_path].append(leaf_node)

    result = ""
    for file, file_leaf_nodes in dict(sorted(leaf_nodes_by_file.items())).items():
        result += f"# {file}\n"
        for leaf_node in file_leaf_nodes:
            result += f"\t{leaf_node}\n"
            summary = component_summaries.get(leaf_node)
            if summary:
                result += f"\tSummary: {summary}\n"

    return result


def _module_identifier(current_module_name: str | None, current_module_path: List[str]) -> tuple[str, List[str]]:
    module_path = list(current_module_path)
    module_name = current_module_name or "<root>"
    return module_name, module_path if module_path else []


def _cluster_modules_single_pass(
    leaf_nodes: List[str],
    components: Dict[str, Node],
    config: Config,
    current_module_tree: dict[str, Any],
    current_module_name: str | None,
    current_module_path: List[str],
    component_summaries: dict[str, str],
    module_timings: List[Dict[str, Any]] | None = None,
    module_timing_callback: Callable[[Dict[str, Any]], None] | None = None,
) -> Dict[str, Any]:
    if not leaf_nodes:
        return {}

    module_name_for_record, module_path_for_record = _module_identifier(
        current_module_name,
        current_module_path,
    )
    start_time = time.perf_counter()
    status = "completed"
    generated_child_modules = 0
    response = ""

    try:
        _, potential_core_components_with_code = format_potential_core_components(leaf_nodes, components)

        if count_tokens(potential_core_components_with_code) <= MAX_TOKEN_PER_MODULE:
            status = "skipped_token_limit"
            logger.debug(f"Skipping clustering for {current_module_name} because the potential core components are too few: {count_tokens(potential_core_components_with_code)} tokens")
            return {}

        valid_leaf_nodes = []
        for leaf_node in leaf_nodes:
            if leaf_node in components:
                valid_leaf_nodes.append(leaf_node)

        for idx, component_id in enumerate(valid_leaf_nodes, start=1):
            if component_id in component_summaries:
                continue
            logger.info(f"[cluster_modules] Summarizing component {idx}/{len(valid_leaf_nodes)}: {component_id}")
            component = components[component_id]
            if component.docstring and component.docstring.strip():
                summary_text = component.docstring.strip()
            else:
                source_code = component.source_code or ""
                if len(source_code) > 4000:
                    source_code = source_code[:4000]
                component_name = component.get_display_name()
                prompt = COMPONENT_SUMMARY_PROMPT.format(
                    component_id=component_id,
                    component_name=component_name,
                    relative_path=component.relative_path,
                    source_code=source_code,
                )
                logger.info(
                    "[cluster_modules] Calling LLM for component summary %s (%d/%d)",
                    component_id,
                    idx,
                    len(valid_leaf_nodes),
                )
                summary_text = call_llm(
                    prompt,
                    config,
                    model=config.main_model,
                    max_tokens=512,
                ).strip()
            component_summaries[component_id] = summary_text

        potential_core_components = format_components_with_summaries(
            valid_leaf_nodes,
            components,
            component_summaries,
        )

        prompt = format_cluster_prompt(potential_core_components, current_module_tree, current_module_name)
        logger.info(
            "[cluster_modules] Calling LLM for clustering. module=%s, components=%d, tokens=%d",
            current_module_name or "<root>",
            len(valid_leaf_nodes),
            count_tokens(potential_core_components),
        )
        response = call_llm(prompt, config, model=config.cluster_model)

        if "<GROUPED_COMPONENTS>" not in response or "</GROUPED_COMPONENTS>" not in response:
            status = "invalid_llm_response"
            logger.error(f"Invalid LLM response format - missing component tags: {response[:200]}...")
            return {}

        response_content = response.split("<GROUPED_COMPONENTS>")[1].split("</GROUPED_COMPONENTS>")[0]
        start = response_content.find("{")
        end = response_content.rfind("}")
        if start == -1 or end == -1 or end <= start:
            status = "invalid_module_tree"
            logger.error("Invalid module tree format - no dict found in LLM response")
            return {}
        dict_text = response_content[start:end + 1]
        module_tree = ast.literal_eval(dict_text)

        if not isinstance(module_tree, dict):
            status = "invalid_module_tree"
            logger.error(f"Invalid module tree format - expected dict, got {type(module_tree)}")
            return {}

        if len(module_tree) <= 1:
            status = "skipped_small_tree"
            logger.debug(f"Skipping clustering for {current_module_name} because the module tree is too small: {len(module_tree)} modules")
            return {}

        if current_module_tree == {}:
            current_module_tree = module_tree
        else:
            value = current_module_tree
            for key in current_module_path:
                value = value[key]["children"]
            for module_name, module_info in module_tree.items():
                if "path" in module_info:
                    del module_info["path"]
                value[module_name] = module_info

        for module_name, module_info in module_tree.items():
            sub_leaf_nodes = module_info.get("components", [])

            valid_sub_leaf_nodes = []
            for node in sub_leaf_nodes:
                if node in components:
                    valid_sub_leaf_nodes.append(node)
                else:
                    logger.warning(f"Skipping invalid sub leaf node '{node}' in module '{module_name}' - not found in components")

            current_module_path.append(module_name)
            module_info["children"] = {}
            module_info["children"] = _cluster_modules_single_pass(
                valid_sub_leaf_nodes,
                components,
                config,
                current_module_tree,
                module_name,
                current_module_path,
                component_summaries,
                module_timings,
                module_timing_callback,
            )
            current_module_path.pop()

        generated_child_modules = len(module_tree)
        return module_tree
    except Exception as e:
        status = "parse_failed"
        logger.error(f"Failed to parse LLM response: {e}. Response: {response[:200]}...")
        return {}
    finally:
        if module_timings is not None:
            elapsed_seconds = time.perf_counter() - start_time
            record = {
                "module_name": module_name_for_record,
                "module_path": module_path_for_record,
                "module_key": "/".join(module_path_for_record) if module_path_for_record else "<root>",
                "component_count": len(leaf_nodes),
                "generated_child_modules": generated_child_modules,
                "elapsed_seconds": round(elapsed_seconds, 4),
                "status": status,
            }
            module_timings.append(record)
            if module_timing_callback is not None:
                module_timing_callback(record)
            logger.info(
                "[phase2] Module clustering timing recorded. module=%s, status=%s, elapsed=%.2fs, components=%d, child_modules=%d",
                "/".join(module_path_for_record) if module_path_for_record else "<root>",
                status,
                elapsed_seconds,
                len(leaf_nodes),
                generated_child_modules,
            )


def _merge_module_trees(base: dict[str, Any], other: dict[str, Any]) -> dict[str, Any]:
    for module_name, module_info in other.items():
        if module_name not in base:
            base[module_name] = module_info
            continue
        target = base[module_name]
        components_a = target.get("components", [])
        components_b = module_info.get("components", [])
        merged_components = list(dict.fromkeys(components_a + components_b))
        target["components"] = merged_components
        children_a = target.get("children", {})
        children_b = module_info.get("children", {})
        target["children"] = _merge_module_trees(children_a, children_b)
    return base


def _bucket_leaf_nodes(leaf_nodes: List[str], components: Dict[str, Node], max_per_bucket: int) -> List[List[str]]:
    buckets_by_dir: dict[str, List[str]] = {}
    for leaf_node in leaf_nodes:
        if leaf_node not in components:
            continue
        rel_path = components[leaf_node].relative_path or ""
        parts = rel_path.replace("\\", "/").split("/")
        key = parts[0] if parts and parts[0] else "root"
        if key not in buckets_by_dir:
            buckets_by_dir[key] = []
        buckets_by_dir[key].append(leaf_node)
    result: List[List[str]] = []
    for group in buckets_by_dir.values():
        start = 0
        while start < len(group):
            end = min(start + max_per_bucket, len(group))
            result.append(group[start:end])
            start = end
    return result


def cluster_modules(
    leaf_nodes: List[str],
    components: Dict[str, Node],
    config: Config,
    current_module_tree: dict[str, Any] = {},
    current_module_name: str = None,
    current_module_path: List[str] = [],
    component_summaries: dict[str, str] | None = None,
    module_timings: List[Dict[str, Any]] | None = None,
    module_timing_callback: Callable[[Dict[str, Any]], None] | None = None,
) -> Dict[str, Any]:
    if component_summaries is None:
        component_summaries = {}

    if not leaf_nodes:
        return {}

    is_root = current_module_tree == {} and current_module_name is None and current_module_path == []

    if not is_root:
        return _cluster_modules_single_pass(
            leaf_nodes,
            components,
            config,
            current_module_tree,
            current_module_name,
            current_module_path,
            component_summaries,
            module_timings,
            module_timing_callback,
        )

    estimated_per_component_tokens = 512
    if estimated_per_component_tokens <= 0:
        estimated_per_component_tokens = 1
    max_components_per_bucket = max(1, MAX_CLUSTER_PROMPT_TOKENS // estimated_per_component_tokens)

    if len(leaf_nodes) <= max_components_per_bucket:
        return _cluster_modules_single_pass(
            leaf_nodes,
            components,
            config,
            current_module_tree,
            current_module_name,
            current_module_path,
            component_summaries,
            module_timings,
            module_timing_callback,
        )

    buckets = _bucket_leaf_nodes(leaf_nodes, components, max_components_per_bucket)
    global_tree: dict[str, Any] = {}

    for bucket_idx, bucket in enumerate(buckets, start=1):
        logger.info(
            "[cluster_modules] Processing bucket %d/%d with %d components",
            bucket_idx,
            len(buckets),
            len(bucket),
        )
        local_tree = _cluster_modules_single_pass(
            bucket,
            components,
            config,
            {},
            None,
            [],
            component_summaries,
            module_timings,
            module_timing_callback,
        )
        if not local_tree:
            continue
        global_tree = _merge_module_trees(global_tree, local_tree)

    return global_tree


# ---------------------------------------------------------------------------
# Path-local clustering
#
# Instead of clustering the WHOLE repository (the multi-hour Phase-2 bottleneck:
# one serial LLM summary per leaf component over thousands of components), this
# clusters ONLY the neighborhood around a set of seed components — e.g. the
# source->sink components of a vulnerability trace. It reuses the same cluster
# prompt and LLM, so the resulting module names are CodeWiki-native, but the
# cost collapses to a single LLM call over a few dozen components (seconds).
# ---------------------------------------------------------------------------

def _build_reverse_index(components: Dict[str, Node]) -> Dict[str, set]:
    """component -> set of components that depend on it (reverse of depends_on)."""
    rev: Dict[str, set] = defaultdict(set)
    for cid, node in components.items():
        for dep in (node.depends_on or set()):
            if dep in components:
                rev[dep].add(cid)
    return rev


def expand_local_neighborhood(
    seed_ids: List[str],
    components: Dict[str, Node],
    hops: int = 1,
    include_same_file: bool = True,
    max_prompt_tokens: int = MAX_CLUSTER_PROMPT_TOKENS,
    reverse_index: Dict[str, set] | None = None,
) -> List[str]:
    """Collect a local component set around ``seed_ids``.

    Expansion = BFS over both directions of the dependency graph (callers and
    callees), plus optionally every component sharing a seed's file. Bounded by
    a code-token budget so a single cluster prompt stays within limits.
    """
    valid_seeds = [s for s in seed_ids if s in components]
    if not valid_seeds:
        return []

    rev = reverse_index if reverse_index is not None else _build_reverse_index(components)

    selected: List[str] = []
    seen: set = set()

    def _try_add(cid: str) -> bool:
        if cid in seen or cid not in components:
            return False
        candidate = selected + [cid]
        _, code = format_potential_core_components(candidate, components)
        if count_tokens(code) > max_prompt_tokens and selected:
            return False  # budget exhausted; keep what we have
        seen.add(cid)
        selected.append(cid)
        return True

    # 1) seeds first (always kept)
    for s in valid_seeds:
        seen.add(s)
        selected.append(s)

    # 2) same-file siblings of the seeds (a natural local module unit)
    if include_same_file:
        seed_files = {components[s].relative_path for s in valid_seeds}
        for cid, node in components.items():
            if node.relative_path in seed_files:
                _try_add(cid)

    # 3) N-hop dependency neighbors (both directions)
    frontier = list(valid_seeds)
    for _ in range(max(0, hops)):
        nxt: List[str] = []
        for cid in frontier:
            neighbors = set(components[cid].depends_on or set()) | rev.get(cid, set())
            for nb in sorted(neighbors):
                if _try_add(nb):
                    nxt.append(nb)
        frontier = nxt
        if not frontier:
            break

    return selected


def _parse_grouped_components(response: str) -> dict[str, Any]:
    """Parse the LLM's <GROUPED_COMPONENTS> dict (same format as Phase-2)."""
    if "<GROUPED_COMPONENTS>" not in response or "</GROUPED_COMPONENTS>" not in response:
        return {}
    body = response.split("<GROUPED_COMPONENTS>")[1].split("</GROUPED_COMPONENTS>")[0]
    start, end = body.find("{"), body.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return {}
    try:
        tree = ast.literal_eval(body[start:end + 1])
    except (ValueError, SyntaxError):
        return {}
    return tree if isinstance(tree, dict) else {}


def _format_components_compact(
    leaf_nodes: List[str],
    components: Dict[str, Node],
    max_code_chars: int = 1200,
) -> str:
    """Like format_potential_core_components, but caps each component's code.

    For local clustering we only need enough of each component to group it, not
    its full body. Large classes/methods (e.g. tokenizers with huge regexes)
    would otherwise blow up the single prompt and make the LLM call slow.
    Components whose source exceeds the cap are shown as a signature + docstring
    + a truncated head.
    """
    by_file = defaultdict(list)
    for cid in leaf_nodes:
        if cid in components:
            by_file[components[cid].relative_path].append(cid)

    out = ""
    for file, ids in dict(sorted(by_file.items())).items():
        out += f"# {file}\n"
        for cid in ids:
            node = components[cid]
            out += f"\t{cid}\n"
            code = node.source_code or ""
            if len(code) <= max_code_chars:
                out += f"{code}\n"
            else:
                sig = node.get_display_name() or node.name
                params = ", ".join(node.parameters) if node.parameters else ""
                doc = (node.docstring or "").strip()
                head = code[:max_code_chars]
                out += f"[{node.component_type}] {sig}({params})\n"
                if doc:
                    out += f'"""{doc[:300]}"""\n'
                out += f"{head}\n... [truncated]\n"
    return out


def _guarantee_assignment(
    must_assign: List[str],
    modules: dict[str, Any],
    comp_to_module: Dict[str, str],
    components: Dict[str, Node],
    reverse_index: Dict[str, set],
) -> None:
    """Ensure every id in ``must_assign`` (e.g. the sink) has a module.

    The cluster prompt is allowed to drop "non-essential" components, so a sink
    can fall out of all groups. For a *locate* task that's unacceptable. Fallback:
      1. the module holding the most of the component's graph neighbors,
      2. a singleton module named after the component's file.
    """
    for cid in must_assign:
        if cid in comp_to_module or cid not in components:
            continue
        neighbors = set(components[cid].depends_on or set()) | reverse_index.get(cid, set())
        votes: Dict[str, int] = defaultdict(int)
        for nb in neighbors:
            m = comp_to_module.get(nb)
            if m:
                votes[m] += 1
        if votes:
            target = max(votes, key=votes.get)
        else:
            stem = os.path.splitext(os.path.basename(components[cid].relative_path))[0]
            target = f"{stem}_module"
        modules.setdefault(target, {"path": components[cid].relative_path, "components": []})
        if cid not in modules[target].get("components", []):
            modules[target].setdefault("components", []).append(cid)
        comp_to_module[cid] = target


def cluster_local_path(
    seed_ids: List[str],
    components: Dict[str, Node],
    config: Config,
    hops: int = 1,
    reverse_index: Dict[str, set] | None = None,
    must_assign: List[str] | None = None,
    max_code_chars: int = 1200,
) -> Dict[str, Any]:
    """Cluster only the neighborhood of ``seed_ids`` with a single LLM call.

    ``must_assign`` (typically the sink components) are guaranteed to receive a
    module even if the LLM omits them. Returns:
        {
          "local_components": [...],
          "modules": { "module_name": {"path":..., "components":[...]}, ... },
          "component_to_module": { component_id: module_name, ... },
        }
    """
    rev = reverse_index if reverse_index is not None else _build_reverse_index(components)
    local_ids = expand_local_neighborhood(
        seed_ids, components, hops=hops, reverse_index=rev
    )
    if not local_ids:
        return {"local_components": [], "modules": {}, "component_to_module": {}}

    code = _format_components_compact(local_ids, components, max_code_chars=max_code_chars)
    prompt = format_cluster_prompt(code)  # CLUSTER_REPO_PROMPT
    logger.info(
        "[cluster_local_path] clustering %d local components (seeds=%d, tokens=%d)",
        len(local_ids), len([s for s in seed_ids if s in components]), count_tokens(code),
    )
    response = call_llm(prompt, config, model=config.cluster_model)
    modules = _parse_grouped_components(response)

    comp_to_module: Dict[str, str] = {}
    for mod_name, mod_info in modules.items():
        for cid in (mod_info.get("components", []) if isinstance(mod_info, dict) else []):
            comp_to_module[cid] = mod_name

    # never leave the sink (or any required component) unassigned
    _guarantee_assignment(must_assign or [], modules, comp_to_module, components, rev)

    return {
        "local_components": local_ids,
        "modules": modules,
        "component_to_module": comp_to_module,
    }


def _common_dir(ids: List[str], components: Dict[str, Node]) -> str:
    """Best-effort module path = common directory of the components' files."""
    paths = [components[c].relative_path for c in ids if c in components and components[c].relative_path]
    if not paths:
        return ""
    if len(paths) == 1:
        return os.path.dirname(paths[0]) or paths[0]
    try:
        return os.path.commonpath(paths)
    except ValueError:
        return os.path.dirname(paths[0])


def local_module_tree(
    seed_ids: List[str],
    components: Dict[str, Node],
    config: Config,
    hops: int = 1,
    reverse_index: Dict[str, set] | None = None,
    must_assign: List[str] | None = None,
    max_depth: int = 2,
    _depth: int = 0,
) -> Dict[str, Any]:
    """Produce a CodeWiki-schema ``module_tree`` for a trace's LOCAL neighborhood.

    Same shape CodeWiki writes to module_tree.json — ``{name: {path, components,
    children}}`` — but scoped to one vulnerability instead of the whole repo. A
    sub-module is recursively subdivided only when its code still exceeds
    MAX_TOKEN_PER_MODULE (mirroring the whole-repo gate), so small neighborhoods
    naturally yield a shallow tree.

    Returns: {"module_tree": {...}, "component_to_module": {...},
              "local_components": [...]}
    """
    rev = reverse_index if reverse_index is not None else _build_reverse_index(components)
    res = cluster_local_path(
        seed_ids, components, config, hops=hops,
        reverse_index=rev, must_assign=must_assign,
    )
    flat_modules = res["modules"]

    tree: Dict[str, Any] = {}
    for name, info in flat_modules.items():
        comps = info.get("components", []) if isinstance(info, dict) else []
        comps = [c for c in comps if c in components]
        node = {
            "path": (info.get("path") if isinstance(info, dict) and info.get("path")
                     else _common_dir(comps, components)),
            "components": comps,
            "children": {},
        }
        # recurse only when this sub-module is still large (same gate as Phase-2)
        if comps and _depth < max_depth and len(comps) > 1:
            _, code = format_potential_core_components(comps, components)
            if count_tokens(code) > MAX_TOKEN_PER_MODULE:
                sub = local_module_tree(
                    comps, components, config, hops=0, reverse_index=rev,
                    max_depth=max_depth, _depth=_depth + 1,
                )
                # only nest if it actually split into >1 child
                if len(sub["module_tree"]) > 1:
                    node["children"] = sub["module_tree"]
        tree[name] = node

    return {
        "module_tree": tree,
        "component_to_module": res["component_to_module"],
        "local_components": res["local_components"],
    }


def find_in_module_tree(module_tree: Dict[str, Any], component_id: str) -> List[str]:
    """Return the path of module names from root to the module containing ``component_id``."""
    for name, info in module_tree.items():
        if component_id in (info.get("components") or []):
            return [name]
        child = find_in_module_tree(info.get("children") or {}, component_id)
        if child:
            return [name] + child
    return []
