import logging
import os
import json
import time
from typing import Dict, List, Any
from copy import deepcopy
import traceback

# Configure logging and monitoring
logger = logging.getLogger(__name__)

MODULE_TIMINGS_FILENAME = "module_timings.log"
MODULE_STATUS_FILENAME = "module_status.json"

# Local imports
from codewiki.src.be.dependency_analyzer import DependencyGraphBuilder
from codewiki.src.be.llm_services import call_llm
from codewiki.src.be.prompt_template import (
    REPO_OVERVIEW_PROMPT,
    MODULE_OVERVIEW_PROMPT,
)
from codewiki.src.be.cluster_modules import cluster_modules
from codewiki.src.config import (
    Config,
    FIRST_MODULE_TREE_FILENAME,
    MODULE_TREE_FILENAME,
    OVERVIEW_FILENAME
)
from codewiki.src.utils import file_manager
from codewiki.src.be.utils import count_tokens
from codewiki.src.be.agent_orchestrator import AgentOrchestrator


class DocumentationGenerator:
    """Main documentation generation orchestrator."""
    
    def __init__(self, config: Config, commit_id: str = None):
        self.config = config
        self.commit_id = commit_id
        self.graph_builder = DependencyGraphBuilder(config)
        self.agent_orchestrator = AgentOrchestrator(config)
        self.phase2_module_timings: List[Dict[str, Any]] = []
        self.phase3_module_timings: List[Dict[str, Any]] = []
        self.module_status_state: Dict[str, Any] = {}

    def _sanitize_module_name(self, name: str) -> str:
        sanitized = "".join(ch if ch.isalnum() or ch in {"_", "-"} else "_" for ch in name)
        return sanitized.strip("_") or "root"

    def _estimate_unique_file_bytes(self, component_ids: List[str], components: Dict[str, Any]) -> int:
        total_bytes = 0
        seen_files: set[str] = set()
        for component_id in component_ids:
            component = components.get(component_id)
            if not component:
                continue
            file_path = component.file_path
            if file_path in seen_files:
                continue
            seen_files.add(file_path)
            try:
                total_bytes += os.path.getsize(file_path)
            except OSError:
                total_bytes += len((component.source_code or "").encode("utf-8"))
        return total_bytes

    def _build_fallback_module_tree(
        self,
        leaf_nodes: List[str],
        components: Dict[str, Any],
        max_components_per_module: int = 80,
        max_bytes_per_module: int = 1_500_000,
    ) -> Dict[str, Any]:
        """Build a deterministic fallback module tree when LLM clustering is unavailable."""
        grouped_leaf_nodes: Dict[str, List[str]] = {}
        for leaf_node in leaf_nodes:
            component = components.get(leaf_node)
            if not component:
                continue
            relative_path = (component.relative_path or "").replace("\\", "/")
            top_level = relative_path.split("/", 1)[0] if "/" in relative_path else (relative_path or "root")
            group_key = self._sanitize_module_name(top_level)
            grouped_leaf_nodes.setdefault(group_key, []).append(leaf_node)

        fallback_tree: Dict[str, Any] = {}
        for group_key, group_nodes in sorted(grouped_leaf_nodes.items()):
            chunk_index = 1
            current_nodes: List[str] = []
            current_bytes = 0
            current_files: set[str] = set()

            for leaf_node in sorted(group_nodes):
                component = components.get(leaf_node)
                if not component:
                    continue
                file_path = component.file_path
                if file_path not in current_files:
                    try:
                        file_bytes = os.path.getsize(file_path)
                    except OSError:
                        file_bytes = len((component.source_code or "").encode("utf-8"))
                else:
                    file_bytes = 0

                should_flush = bool(current_nodes) and (
                    len(current_nodes) >= max_components_per_module
                    or current_bytes + file_bytes > max_bytes_per_module
                )
                if should_flush:
                    module_name = f"{group_key}_{chunk_index:03d}"
                    fallback_tree[module_name] = {
                        "components": list(current_nodes),
                        "children": {},
                        "path": group_key,
                    }
                    chunk_index += 1
                    current_nodes = []
                    current_bytes = 0
                    current_files = set()

                current_nodes.append(leaf_node)
                if file_path not in current_files:
                    current_files.add(file_path)
                    current_bytes += file_bytes

            if current_nodes:
                module_name = f"{group_key}_{chunk_index:03d}"
                fallback_tree[module_name] = {
                    "components": list(current_nodes),
                    "children": {},
                    "path": group_key,
                }

        logger.warning(
            "Using fallback module tree with %d modules because LLM clustering did not produce a usable module tree.",
            len(fallback_tree),
        )
        return fallback_tree

    def _ensure_module_tree(
        self,
        module_tree: Dict[str, Any] | None,
        leaf_nodes: List[str],
        components: Dict[str, Any],
        source: str,
    ) -> Dict[str, Any]:
        if module_tree:
            return module_tree

        if not leaf_nodes:
            return {}

        fallback_tree = self._build_fallback_module_tree(leaf_nodes, components)
        if not fallback_tree:
            raise ValueError(f"{source} produced an empty module tree and fallback bucketing also failed.")
        return fallback_tree

    def _load_module_tree_with_recovery(self, working_dir: str) -> tuple[Dict[str, Any], Dict[str, Any]]:
        """Load module trees and recover module_tree.json from first_module_tree.json if needed."""
        module_tree_path = os.path.join(working_dir, MODULE_TREE_FILENAME)
        first_module_tree_path = os.path.join(working_dir, FIRST_MODULE_TREE_FILENAME)

        first_module_tree = file_manager.load_json(first_module_tree_path) or {}
        module_tree, loaded_from = file_manager.load_json_with_fallback(
            module_tree_path,
            first_module_tree_path,
        )
        module_tree = module_tree or {}

        if loaded_from == first_module_tree_path and first_module_tree:
            logger.warning(
                "Recovered %s from %s after primary module tree load failure.",
                module_tree_path,
                first_module_tree_path,
            )
            file_manager.save_json(first_module_tree, module_tree_path)

        return module_tree, first_module_tree

    def acquire_run_lock(self):
        """Prevent concurrent writers from using the same docs directory."""
        working_dir = os.path.abspath(self.config.docs_dir)
        return file_manager.create_directory_lock(working_dir)

    def _status_timestamp(self) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S%z")

    def _module_timings_log_path(self, working_dir: str) -> str:
        return os.path.join(working_dir, MODULE_TIMINGS_FILENAME)

    def ensure_module_timings_log(self, working_dir: str) -> None:
        log_path = self._module_timings_log_path(working_dir)
        if not os.path.exists(log_path):
            file_manager.save_text("", log_path)

    def _append_module_timing_log(self, phase: str, record: Dict[str, Any], working_dir: str) -> None:
        self.ensure_module_timings_log(working_dir)
        log_record = {
            "timestamp": self._status_timestamp(),
            "phase": phase,
            **record,
        }
        file_manager.append_text(json.dumps(log_record, ensure_ascii=False) + "\n", self._module_timings_log_path(working_dir))

    def record_phase2_timing(self, record: Dict[str, Any], working_dir: str) -> None:
        self._append_module_timing_log("phase2_module_clustering", record, working_dir)

    def _load_module_status_state(self, working_dir: str) -> None:
        status_path = os.path.join(working_dir, MODULE_STATUS_FILENAME)
        try:
            existing_state = file_manager.load_json(status_path) or {}
        except Exception as exc:
            logger.warning("Failed to load module status state from %s: %s", status_path, exc)
            existing_state = {}

        modules = existing_state.get("modules", {})
        if not isinstance(modules, dict):
            modules = {}

        self.module_status_state = {
            "repo_path": self.config.repo_path,
            "commit_id": self.commit_id,
            "updated_at": self._status_timestamp(),
            "modules": modules,
        }

    def _persist_module_status_state(self, working_dir: str) -> None:
        if not self.module_status_state:
            return

        self.module_status_state["repo_path"] = self.config.repo_path
        self.module_status_state["commit_id"] = self.commit_id
        self.module_status_state["updated_at"] = self._status_timestamp()
        status_path = os.path.join(working_dir, MODULE_STATUS_FILENAME)
        file_manager.save_json(self.module_status_state, status_path)

    def _update_module_status(
        self,
        module_name: str,
        module_path: List[str],
        module_kind: str,
        status: str,
        working_dir: str,
        elapsed_seconds: float | None = None,
        error: str | None = None,
    ) -> None:
        if not self.module_status_state:
            self._load_module_status_state(working_dir)

        module_key = self._build_module_key(module_path, module_name)
        output_path = self._get_stage3_output_path(module_name, module_path, working_dir, module_kind)
        modules = self.module_status_state.setdefault("modules", {})
        existing_record = modules.get(module_key, {})
        timestamp = self._status_timestamp()

        attempts = existing_record.get("attempts", 0)
        if status == "running":
            attempts += 1

        record = {
            "module_name": module_name,
            "module_path": list(module_path),
            "module_key": module_key,
            "module_kind": module_kind,
            "status": status,
            "output_file": os.path.basename(output_path),
            "output_exists": os.path.exists(output_path),
            "attempts": attempts,
            "updated_at": timestamp,
        }

        started_at = existing_record.get("started_at")
        if status == "running":
            record["started_at"] = timestamp
        elif started_at:
            record["started_at"] = started_at

        if elapsed_seconds is not None:
            record["elapsed_seconds"] = round(elapsed_seconds, 4)
        elif "elapsed_seconds" in existing_record:
            record["elapsed_seconds"] = existing_record["elapsed_seconds"]

        if error:
            record["last_error"] = error
        elif status != "failed" and "last_error" in existing_record:
            record["last_error"] = existing_record["last_error"]

        modules[module_key] = record
        self._persist_module_status_state(working_dir)
    
    def create_documentation_metadata(self, working_dir: str, components: Dict[str, Any], num_leaf_nodes: int):
        """Create a metadata file with documentation generation information."""
        from datetime import datetime
        self.ensure_module_timings_log(working_dir)
        
        metadata = {
            "generation_info": {
                "timestamp": datetime.now().isoformat(),
                "main_model": self.config.main_model,
                "generator_version": "1.0.0",
                "repo_path": self.config.repo_path,
                "commit_id": self.commit_id
            },
            "statistics": {
                "total_components": len(components),
                "leaf_nodes": num_leaf_nodes,
                "max_depth": self.config.max_depth
            },
            "files_generated": [
                "overview.md",
                "module_tree.json",
                "first_module_tree.json",
                MODULE_TIMINGS_FILENAME,
                MODULE_STATUS_FILENAME,
            ]
        }
        
        # Add generated markdown files to the metadata
        try:
            for file_path in os.listdir(working_dir):
                if file_path.endswith('.md') and file_path not in metadata["files_generated"]:
                    metadata["files_generated"].append(file_path)
        except Exception as e:
            logger.warning(f"Could not list generated files: {e}")
        
        metadata_path = os.path.join(working_dir, "metadata.json")
        file_manager.save_json(metadata, metadata_path)

    def _build_module_key(self, module_path: List[str], fallback_name: str) -> str:
        return "/".join(module_path) if module_path else fallback_name

    def _get_stage3_output_path(self, module_name: str, module_path: List[str], working_dir: str, module_kind: str) -> str:
        if module_kind == "repository_overview":
            return os.path.join(working_dir, OVERVIEW_FILENAME)
        return os.path.join(working_dir, f"{module_name}.md")

    def _get_stage3_status(self, module_name: str, module_path: List[str], working_dir: str, module_kind: str) -> str | None:
        overview_docs_path = os.path.join(working_dir, OVERVIEW_FILENAME)
        if os.path.exists(overview_docs_path):
            return "skipped_overview_exists"

        output_path = self._get_stage3_output_path(module_name, module_path, working_dir, module_kind)
        if os.path.exists(output_path):
            return "skipped_doc_exists"

        return None

    def _record_phase3_timing(
        self,
        module_name: str,
        module_path: List[str],
        module_kind: str,
        elapsed_seconds: float,
        status: str,
        working_dir: str,
    ) -> None:
        output_path = self._get_stage3_output_path(module_name, module_path, working_dir, module_kind)
        module_key = self._build_module_key(module_path, module_name)
        record = {
            "module_name": module_name,
            "module_path": list(module_path),
            "module_key": module_key,
            "module_kind": module_kind,
            "elapsed_seconds": round(elapsed_seconds, 4),
            "status": status,
            "output_file": os.path.basename(output_path),
        }
        self.phase3_module_timings.append(record)
        self._append_module_timing_log("phase3_module_documentation", record, working_dir)
        logger.info(
            "[phase3] Module documentation timing recorded. module=%s, kind=%s, status=%s, elapsed=%.2fs",
            module_key,
            module_kind,
            status,
            elapsed_seconds,
        )

    
    def get_processing_order(self, module_tree: Dict[str, Any], parent_path: List[str] = []) -> List[tuple[List[str], str]]:
        """Get the processing order using topological sort (leaf modules first)."""
        processing_order = []
        
        def collect_modules(tree: Dict[str, Any], path: List[str]):
            for module_name, module_info in tree.items():
                current_path = path + [module_name]
                
                # If this module has children, process them first
                if module_info.get("children") and isinstance(module_info["children"], dict) and module_info["children"]:
                    collect_modules(module_info["children"], current_path)
                    # Add this parent module after its children
                    processing_order.append((current_path, module_name))
                else:
                    # This is a leaf module, add it immediately
                    processing_order.append((current_path, module_name))
        
        collect_modules(module_tree, parent_path)
        return processing_order

    def is_leaf_module(self, module_info: Dict[str, Any]) -> bool:
        """Check if a module is a leaf module (has no children or empty children)."""
        children = module_info.get("children", {})
        return not children or (isinstance(children, dict) and len(children) == 0)

    def build_overview_structure(self, module_tree: Dict[str, Any], module_path: List[str],
                                 working_dir: str) -> Dict[str, Any]:
        """Build structure for overview generation with 1-depth children docs and target indicator."""
        
        processed_module_tree = deepcopy(module_tree)
        module_info = processed_module_tree
        for path_part in module_path:
            module_info = module_info[path_part]
            if path_part != module_path[-1]:
                module_info = module_info.get("children", {})
            else:
                module_info["is_target_for_overview_generation"] = True

        if "children" in module_info:
            module_info = module_info["children"]

        max_overview_tokens = 80_000
        current_tokens = count_tokens(json.dumps(processed_module_tree))

        for child_name, child_info in module_info.items():
            docs_path = os.path.join(working_dir, f"{child_name}.md")
            if not os.path.exists(docs_path):
                logger.warning(f"Module docs not found at {docs_path}")
                child_info["docs"] = ""
                continue

            if current_tokens >= max_overview_tokens:
                logger.warning(f"Skipping docs content for child module '{child_name}' to keep overview prompt within token limit")
                child_info["docs"] = ""
                continue

            full_text = file_manager.load_text(docs_path)
            available_tokens = max_overview_tokens - current_tokens
            estimated_text_tokens = count_tokens(full_text)

            if estimated_text_tokens <= available_tokens:
                child_info["docs"] = full_text
                current_tokens += estimated_text_tokens
            else:
                ratio = available_tokens / max(1, estimated_text_tokens)
                cutoff_chars = int(len(full_text) * ratio)
                cutoff_chars = max(0, cutoff_chars)
                truncated_text = full_text[:cutoff_chars]
                child_info["docs"] = truncated_text
                current_tokens += count_tokens(truncated_text)

        return processed_module_tree

    async def generate_module_documentation(self, components: Dict[str, Any], leaf_nodes: List[str]) -> str:
        """Generate documentation for all modules using dynamic programming approach."""
        # Prepare output directory
        working_dir = os.path.abspath(self.config.docs_dir)
        file_manager.ensure_directory(working_dir)
        self.ensure_module_timings_log(working_dir)
        self.phase3_module_timings = []
        self._load_module_status_state(working_dir)
        module_tree, first_module_tree = self._load_module_tree_with_recovery(working_dir)
        
        # Get processing order (leaf modules first)
        processing_order = self.get_processing_order(first_module_tree)

        
        # Process modules in dependency order
        final_module_tree = module_tree
        processed_modules = set()

        if len(module_tree) > 0:
            for module_path, module_name in processing_order:
                module_key = self._build_module_key(module_path, module_name)
                start_time = 0.0
                module_kind = "unknown"
                try:
                    # Get the module info from the tree
                    module_info = module_tree
                    for path_part in module_path:
                        module_info = module_info[path_part]
                        if path_part != module_path[-1]:  # Not the last part
                            module_info = module_info.get("children", {})
                    
                    # Skip if already processed
                    if module_key in processed_modules:
                        continue
                    
                    # Process the module
                    module_kind = "leaf_module" if self.is_leaf_module(module_info) else "parent_module"
                    initial_status = self._get_stage3_status(module_name, module_path, working_dir, module_kind)
                    module_status = initial_status or "completed"
                    self._update_module_status(
                        module_name=module_name,
                        module_path=module_path,
                        module_kind=module_kind,
                        status=initial_status or "running",
                        working_dir=working_dir,
                    )
                    start_time = time.perf_counter()
                    if self.is_leaf_module(module_info):
                        logger.info(f"📄 Processing leaf module: {module_key}")
                        final_module_tree = await self.agent_orchestrator.process_module(
                            module_name, components, module_info["components"], module_path, working_dir
                        )
                    else:
                        logger.info(f"📁 Processing parent module: {module_key}")
                        final_module_tree = await self.generate_parent_module_docs(
                            module_path, working_dir
                        )
                    elapsed_seconds = time.perf_counter() - start_time
                    self._record_phase3_timing(
                        module_name=module_name,
                        module_path=module_path,
                        module_kind=module_kind,
                        elapsed_seconds=elapsed_seconds,
                        status=module_status,
                        working_dir=working_dir,
                    )
                    self._update_module_status(
                        module_name=module_name,
                        module_path=module_path,
                        module_kind=module_kind,
                        status=module_status,
                        working_dir=working_dir,
                        elapsed_seconds=elapsed_seconds,
                    )
                    
                    processed_modules.add(module_key)
                    
                except Exception as e:
                    elapsed_seconds = time.perf_counter() - start_time if start_time else 0.0
                    self._record_phase3_timing(
                        module_name=module_name,
                        module_path=module_path,
                        module_kind=module_kind,
                        elapsed_seconds=elapsed_seconds,
                        status="failed",
                        working_dir=working_dir,
                    )
                    self._update_module_status(
                        module_name=module_name,
                        module_path=module_path,
                        module_kind=module_kind,
                        status="failed",
                        working_dir=working_dir,
                        elapsed_seconds=elapsed_seconds,
                        error=str(e),
                    )
                    logger.error(f"Failed to process module {module_key}: {str(e)}")
                    continue

            # Generate repo overview
            logger.info(f"📚 Generating repository overview")
            repo_name = os.path.basename(os.path.normpath(self.config.repo_path))
            overview_status = self._get_stage3_status(repo_name, [], working_dir, "repository_overview") or "completed"
            overview_start = time.perf_counter()
            self._update_module_status(
                module_name=repo_name,
                module_path=[],
                module_kind="repository_overview",
                status=overview_status if overview_status.startswith("skipped_") else "running",
                working_dir=working_dir,
            )
            try:
                final_module_tree = await self.generate_parent_module_docs(
                    [], working_dir
                )
                overview_elapsed = time.perf_counter() - overview_start
                self._record_phase3_timing(
                    module_name=repo_name,
                    module_path=[],
                    module_kind="repository_overview",
                    elapsed_seconds=overview_elapsed,
                    status=overview_status,
                    working_dir=working_dir,
                )
                self._update_module_status(
                    module_name=repo_name,
                    module_path=[],
                    module_kind="repository_overview",
                    status=overview_status,
                    working_dir=working_dir,
                    elapsed_seconds=overview_elapsed,
                )
            except Exception as e:
                overview_elapsed = time.perf_counter() - overview_start
                self._record_phase3_timing(
                    module_name=repo_name,
                    module_path=[],
                    module_kind="repository_overview",
                    elapsed_seconds=overview_elapsed,
                    status="failed",
                    working_dir=working_dir,
                )
                self._update_module_status(
                    module_name=repo_name,
                    module_path=[],
                    module_kind="repository_overview",
                    status="failed",
                    working_dir=working_dir,
                    elapsed_seconds=overview_elapsed,
                    error=str(e),
                )
                raise
        else:
            repo_name = os.path.basename(os.path.normpath(self.config.repo_path))
            estimated_repo_bytes = self._estimate_unique_file_bytes(leaf_nodes, components)
            raise ValueError(
                "Module clustering did not produce a usable module tree, so whole-repo generation was blocked "
                f"to avoid oversize requests. repo={repo_name}, unique_file_bytes={estimated_repo_bytes}"
            )
        
        return working_dir

    async def generate_parent_module_docs(self, module_path: List[str], 
                                        working_dir: str) -> Dict[str, Any]:
        """Generate documentation for a parent module based on its children's documentation."""
        module_name = module_path[-1] if len(module_path) >= 1 else os.path.basename(os.path.normpath(self.config.repo_path))

        logger.info(f"Generating parent documentation for: {module_name}")
        
        # Load module tree
        module_tree, _ = self._load_module_tree_with_recovery(working_dir)

        # check if overview docs already exists
        overview_docs_path = os.path.join(working_dir, OVERVIEW_FILENAME)
        if os.path.exists(overview_docs_path):
            logger.info(f"✓ Overview docs already exists at {overview_docs_path}")
            return module_tree

        # check if parent docs already exists
        parent_docs_path = os.path.join(working_dir, f"{module_name if len(module_path) >= 1 else OVERVIEW_FILENAME.replace('.md', '')}.md")
        if os.path.exists(parent_docs_path):
            logger.info(f"✓ Parent docs already exists at {parent_docs_path}")
            return module_tree

        if len(module_path) >= 1:
            repo_structure = self.build_overview_structure(module_tree, module_path, working_dir)
            prompt = MODULE_OVERVIEW_PROMPT.format(
                module_name=module_name,
                repo_structure=json.dumps(repo_structure, indent=4)
            )
        else:
            module_summaries: list[str] = []
            for child_name, child_info in module_tree.items():
                docs_path = os.path.join(working_dir, f"{child_name}.md")
                if not os.path.exists(docs_path):
                    logger.warning(f"Module docs not found at {docs_path}")
                    continue
                child_text = file_manager.load_text(docs_path)
                if len(child_text) > 8000:
                    child_text = child_text[:8000]
                summary_prompt = (
                    f"You are an AI documentation assistant. "
                    f"Summarize the module '{child_name}' in the repository '{module_name}'.\n\n"
                    f"Provide a concise overview covering:\n"
                    f"- The purpose of the module\n"
                    f"- Its main responsibilities and features\n"
                    f"- How it interacts with other parts of the system\n\n"
                    f"Write 1-3 short paragraphs.\n\n"
                    f"<MODULE_DOC>\n{child_text}\n</MODULE_DOC>\n"
                )
                try:
                    summary = call_llm(summary_prompt, self.config)
                except Exception as e:
                    logger.error(f"Error summarizing module {child_name} for repo overview: {str(e)}")
                    continue
                module_summaries.append(f"Module: {child_name}\nSummary:\n{summary.strip()}")
            combined_summaries = "\n\n".join(module_summaries)
            prompt = REPO_OVERVIEW_PROMPT.format(
                repo_name=module_name,
                repo_structure=combined_summaries
            )
        
        try:
            parent_docs = call_llm(prompt, self.config)
            
            start_tag = "<OVERVIEW>"
            end_tag = "</OVERVIEW>"
            start_index = parent_docs.find(start_tag)
            end_index = parent_docs.rfind(end_tag)
            if start_index != -1 and end_index != -1 and end_index > start_index:
                start_index += len(start_tag)
                parent_content = parent_docs[start_index:end_index].strip()
            else:
                logger.warning(
                    f"OVERVIEW tags not found or malformed in LLM response for {module_name}, "
                    "saving full response as documentation"
                )
                parent_content = parent_docs.strip()
            file_manager.save_text(parent_content, parent_docs_path)
            
            logger.debug(f"Successfully generated parent documentation for: {module_name}")
            return module_tree
            
        except Exception as e:
            logger.error(f"Error generating parent documentation for {module_name}: {str(e)}")
            raise
    
    async def run(self) -> None:
        """Run the complete documentation generation process using dynamic programming."""
        try:
            working_dir = os.path.abspath(self.config.docs_dir)
            file_manager.ensure_directory(working_dir)
            with self.acquire_run_lock():
                # Build dependency graph
                components, leaf_nodes = self.graph_builder.build_dependency_graph()

                logger.debug(f"Found {len(leaf_nodes)} leaf nodes")
                # logger.debug(f"Leaf nodes:\n{'\n'.join(sorted(leaf_nodes)[:200])}")
                # exit()
                
                # Cluster modules
                first_module_tree_path = os.path.join(working_dir, FIRST_MODULE_TREE_FILENAME)
                module_tree_path = os.path.join(working_dir, MODULE_TREE_FILENAME)
                
                # Check if module tree exists
                if os.path.exists(first_module_tree_path):
                    logger.debug(f"Module tree found at {first_module_tree_path}")
                    module_tree = file_manager.load_json(first_module_tree_path)
                else:
                    logger.debug(f"Module tree not found at {module_tree_path}, clustering modules")
                    self.phase2_module_timings = []
                    module_tree = cluster_modules(
                        leaf_nodes,
                        components,
                        self.config,
                        module_timings=self.phase2_module_timings,
                        module_timing_callback=lambda record: self.record_phase2_timing(record, working_dir),
                    )
                module_tree = self._ensure_module_tree(
                    module_tree,
                    leaf_nodes,
                    components,
                    source="Module clustering",
                )
                file_manager.save_json(module_tree, first_module_tree_path)
                
                file_manager.save_json(module_tree, module_tree_path)
                
                logger.debug(f"Grouped components into {len(module_tree)} modules")
                
                # Generate module documentation using dynamic programming approach
                # This processes leaf modules first, then parent modules
                working_dir = await self.generate_module_documentation(components, leaf_nodes)
                
                # Create documentation metadata
                self.create_documentation_metadata(working_dir, components, len(leaf_nodes))
                
                logger.debug(f"Documentation generation completed successfully using dynamic programming!")
                logger.debug(f"Processing order: leaf modules → parent modules → repository overview")
                logger.debug(f"Documentation saved to: {working_dir}")
            
        except Exception as e:
            logger.error(f"Documentation generation failed: {str(e)}")
            logger.error(f"Traceback: {traceback.format_exc()}")
            raise
