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
