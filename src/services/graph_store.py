"""
graph_store.py — 知识图谱存储与 GraphRAG 核心服务

Schema（实体类型）:
    Paper, Method, Model, Task, Dataset, Metric, Concept, Finding

关系类型:
    proposes, improves, uses, evaluates_on, compared_with,
    achieves, applied_to, related_to

主要功能:
    1. build_entity_graph_from_papers  — 从 reading_agent 结构化输出构建初始图谱
    2. merge_kg_triples                — 将 LLM 抽取的三元组合并进图谱（去重 + 归一化）
    3. build_communities               — Louvain 社区聚类
    4. save / load entity graph
    5. graph_summary
    6. rerank_chunks_by_entity_graph   — GraphRAG 三级检索重排
"""
from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from typing import Any

from src.core.config import config
from src.utils.log_utils import setup_logger

logger = setup_logger(__name__)


# ============================================================
# 常量
# ============================================================

VALID_ENTITY_TYPES = {
    "Paper", "Method", "Model", "Task",
    "Dataset", "Metric", "Concept", "Finding",
}

VALID_RELATION_TYPES = {
    "proposes", "improves", "uses", "evaluates_on",
    "compared_with", "achieves", "applied_to", "related_to",
}

# 关系权重（用于图传播）
_RELATION_WEIGHT: dict[str, float] = {
    "proposes":      1.0,
    "improves":      0.95,
    "evaluates_on":  0.9,
    "uses":          0.8,
    "compared_with": 0.75,
    "achieves":      0.85,
    "applied_to":    0.8,
    "related_to":    0.5,
}

# 实体类型在图传播中的重要性权重
_TYPE_BOOST: dict[str, float] = {
    "Method":   1.2,
    "Model":    1.15,
    "Dataset":  1.1,
    "Metric":   1.1,
    "Task":     1.05,
    "Concept":  1.0,
    "Finding":  0.95,
    "Paper":    0.9,
}


# ============================================================
# 工具函数
# ============================================================

def _tokenize(text: str) -> list[str]:
    if not text:
        return []
    return re.findall(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]{2,}", text.lower())


def _normalize_text(text: str) -> str:
    """去除标点、多余空白，转小写，用于实体归一化键"""
    text = re.sub(r"[\(\)\[\]\{\}\|/\\,;:\"'`~!@#$%^&*_+=<>?]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text.lower()


def _entity_id(entity_type: str, text: str) -> str:
    return f"{entity_type.lower()}:{_normalize_text(text)}"


def _relation_weight(rel: str) -> float:
    return _RELATION_WEIGHT.get(rel, 0.5)


def _type_boost(node_type: str) -> float:
    return _TYPE_BOOST.get(node_type, 1.0)


def _safe_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    if isinstance(value, str):
        return [x.strip() for x in value.split(",") if x.strip()] if "," in value else ([value.strip()] if value.strip() else [])
    return []


# ============================================================
# 图谱文件路径
# ============================================================

def _graph_dir() -> str:
    root = os.path.join(config.get("SAVE_DIR"), "knowledge_graphs")
    os.makedirs(root, exist_ok=True)
    return root


def _graph_path(db_id: str) -> str:
    return os.path.join(_graph_dir(), f"{db_id}.json")


# ============================================================
# 图谱构建 — 从 reading_agent 结构化输出
# ============================================================

def build_entity_graph_from_papers(
    papers: list[dict[str, Any]],
    extracted_papers: list[Any],
    db_id: str,
) -> dict[str, Any]:
    """
    从 reading_agent 提取的结构化论文数据构建初始知识图谱。
    使用标准 Schema（Paper/Method/Model/Dataset/Metric/Task/Concept/Finding）。
    所有实体通过归一化键去重。
    """
    graph = _empty_graph(db_id)
    edge_seen: set[tuple[str, str, str]] = set()

    def add_node(node_id: str, node_type: str, label: str) -> None:
        if node_id not in graph["nodes"]:
            graph["nodes"][node_id] = {
                "id": node_id,
                "type": node_type,
                "label": label,
                "norm_label": _normalize_text(label),
            }
        # 始终更新别名索引
        graph["entity_aliases"][graph["nodes"][node_id]["norm_label"]] = node_id

    def add_edge(src: str, dst: str, rel: str) -> None:
        key = (src, dst, rel)
        if key in edge_seen or src == dst:
            return
        edge_seen.add(key)
        graph["edges"].append({
            "source": src,
            "target": dst,
            "type": rel,
            "weight": _relation_weight(rel),
        })

    for idx, paper in enumerate(papers):
        paper_id_raw = str(paper.get("paper_id") or paper.get("id") or f"paper_{idx}")
        paper_node_id = _entity_id("Paper", paper_id_raw)
        title = str(paper.get("title", paper_id_raw))
        add_node(paper_node_id, "Paper", title)
        graph["paper_entities"][paper_id_raw] = [paper_node_id]

        extracted = extracted_papers[idx] if idx < len(extracted_papers) else None
        if extracted is None:
            continue

        ext: dict[str, Any] = (
            extracted.model_dump() if hasattr(extracted, "model_dump") else
            extracted if isinstance(extracted, dict) else {}
        )

        # Method
        method_name = str((ext.get("key_methodology") or {}).get("name") or "").strip()
        if method_name:
            mid = _entity_id("Method", method_name)
            add_node(mid, "Method", method_name)
            add_edge(paper_node_id, mid, "proposes")
            graph["paper_entities"][paper_id_raw].append(mid)

        # Datasets → Dataset nodes
        for ds in _safe_list(ext.get("datasets_used")):
            did = _entity_id("Dataset", ds)
            add_node(did, "Dataset", ds)
            add_edge(paper_node_id, did, "uses")
            if method_name:
                add_edge(_entity_id("Method", method_name), did, "evaluates_on")
            graph["paper_entities"][paper_id_raw].append(did)

        # Metrics → Metric nodes
        for metric in _safe_list(ext.get("evaluation_metrics")):
            meid = _entity_id("Metric", metric)
            add_node(meid, "Metric", metric)
            if method_name:
                add_edge(_entity_id("Method", method_name), meid, "achieves")
            else:
                add_edge(paper_node_id, meid, "achieves")
            graph["paper_entities"][paper_id_raw].append(meid)

        # Core problem → Task node
        core_problem = str(ext.get("core_problem") or "").strip()
        if core_problem:
            task_label = core_problem[:100]
            tid = _entity_id("Task", task_label)
            add_node(tid, "Task", task_label)
            add_edge(paper_node_id, tid, "applied_to")
            graph["paper_entities"][paper_id_raw].append(tid)

        # Contributions → Finding nodes
        for contrib in _safe_list(ext.get("contributions")):
            fid = _entity_id("Finding", contrib[:120])
            add_node(fid, "Finding", contrib[:120])
            add_edge(paper_node_id, fid, "related_to")
            graph["paper_entities"][paper_id_raw].append(fid)

    _update_stats(graph)
    return graph


# ============================================================
# 图谱构建 — 合并 LLM 抽取的三元组（KG Extraction Prompt 输出）
# ============================================================

def merge_kg_triples(
    graph: dict[str, Any],
    kg_output: dict[str, Any],
    paper_id_raw: str | None = None,
) -> dict[str, Any]:
    """
    将 kg_extraction_prompt 输出的 JSON（entities + relations）合并进现有图谱。
    自动归一化去重：相同 norm_label 的实体只保留一个节点。

    Args:
        graph:        现有图谱（in-place 修改）
        kg_output:    LLM 输出的 {"entities": [...], "relations": [...]}
        paper_id_raw: 可选，关联到哪篇论文的 paper_entities 列表
    """
    if not isinstance(kg_output, dict):
        return graph

    # ---- 1. 处理实体 ----
    # local_id → canonical graph node_id 的映射
    local_id_map: dict[str, str] = {}

    for ent in kg_output.get("entities", []):
        raw_name = str(ent.get("name", "")).strip()
        raw_type = str(ent.get("type", "Concept")).strip()
        local_id = str(ent.get("id", "")).strip()

        if not raw_name:
            continue
        # 类型校正
        if raw_type not in VALID_ENTITY_TYPES:
            raw_type = "Concept"

        norm = _normalize_text(raw_name)
        # 检查是否已存在相同归一化名称的节点
        if norm in graph["entity_aliases"]:
            canonical_id = graph["entity_aliases"][norm]
        else:
            canonical_id = _entity_id(raw_type, raw_name)
            graph["nodes"][canonical_id] = {
                "id": canonical_id,
                "type": raw_type,
                "label": raw_name,
                "norm_label": norm,
            }
            graph["entity_aliases"][norm] = canonical_id

        local_id_map[local_id] = canonical_id

        # 关联到论文
        if paper_id_raw:
            graph["paper_entities"].setdefault(paper_id_raw, [])
            if canonical_id not in graph["paper_entities"][paper_id_raw]:
                graph["paper_entities"][paper_id_raw].append(canonical_id)

    # ---- 2. 处理关系 ----
    edge_seen = {(e["source"], e["target"], e["type"]) for e in graph["edges"]}

    for rel in kg_output.get("relations", []):
        src_local = str(rel.get("source", "")).strip()
        dst_local = str(rel.get("target", "")).strip()
        rel_type = str(rel.get("relation", "related_to")).strip()

        if rel_type not in VALID_RELATION_TYPES:
            rel_type = "related_to"

        src_id = local_id_map.get(src_local)
        dst_id = local_id_map.get(dst_local)

        if not src_id or not dst_id or src_id == dst_id:
            continue

        key = (src_id, dst_id, rel_type)
        if key in edge_seen:
            continue
        edge_seen.add(key)

        graph["edges"].append({
            "source": src_id,
            "target": dst_id,
            "type": rel_type,
            "weight": _relation_weight(rel_type),
        })

    _update_stats(graph)
    return graph


# ============================================================
# 社区聚类 — Louvain（纯 Python 实现，无需额外依赖）
# ============================================================

def build_communities(graph: dict[str, Any]) -> dict[str, Any]:
    """
    使用 Louvain 算法对图谱节点进行社区聚类。
    结果写入 graph["communities"]，格式：
        {
          "0": {"nodes": [...], "summary": ""},
          "1": {"nodes": [...], "summary": ""},
          ...
        }
    """
    nodes = list(graph["nodes"].keys())
    if not nodes:
        graph["communities"] = {}
        return graph

    # 构建邻接表（无向）
    adj: dict[str, dict[str, float]] = defaultdict(dict)
    for edge in graph["edges"]:
        s, t, w = edge["source"], edge["target"], float(edge.get("weight", 1.0))
        adj[s][t] = adj[s].get(t, 0) + w
        adj[t][s] = adj[t].get(s, 0) + w

    # 初始化：每个节点自成一个社区
    community: dict[str, int] = {n: i for i, n in enumerate(nodes)}

    total_weight = sum(
        w for nbrs in adj.values() for w in nbrs.values()
    ) / 2 or 1.0

    # 预计算每个社区的总度（sigma_tot），避免 O(N²) 重复计算
    sigma_tot: dict[int, float] = {}
    for n in nodes:
        c = community[n]
        sigma_tot[c] = sigma_tot.get(c, 0.0) + sum(adj[n].values())

    def _modularity_gain(node: str, from_comm: int, to_comm: int) -> float:
        """计算将 node 从 from_comm 移到 to_comm 的净模块度增益"""
        k_i = sum(adj[node].values())
        # 与目标社区的内部连接权重
        k_i_in_to = sum(w for nbr, w in adj[node].items() if community[nbr] == to_comm)
        # 与当前社区的内部连接权重（移出损失）
        k_i_in_from = sum(w for nbr, w in adj[node].items() if community[nbr] == from_comm and nbr != node)
        sigma_to = sigma_tot.get(to_comm, 0.0)
        sigma_from = sigma_tot.get(from_comm, 0.0) - k_i  # 移出后 from_comm 的 sigma_tot
        gain_join = k_i_in_to / total_weight - (sigma_to * k_i) / (2 * total_weight ** 2)
        gain_leave = k_i_in_from / total_weight - (sigma_from * k_i) / (2 * total_weight ** 2)
        return gain_join - gain_leave

    # 迭代优化（最多 10 轮）
    for _ in range(10):
        improved = False
        for node in nodes:
            current_comm = community[node]
            best_comm = current_comm
            best_gain = 0.0

            neighbor_comms = {community[nbr] for nbr in adj.get(node, {})} - {current_comm}
            for nc in neighbor_comms:
                gain = _modularity_gain(node, current_comm, nc)
                if gain > best_gain:
                    best_gain = gain
                    best_comm = nc

            if best_comm != current_comm:
                k_i = sum(adj[node].values())
                sigma_tot[current_comm] = sigma_tot.get(current_comm, 0.0) - k_i
                sigma_tot[best_comm] = sigma_tot.get(best_comm, 0.0) + k_i
                community[node] = best_comm
                improved = True

        if not improved:
            break

    # 重新编号社区（连续整数）
    unique_comms = sorted(set(community.values()))
    remap = {old: new for new, old in enumerate(unique_comms)}
    community = {n: remap[c] for n, c in community.items()}

    # 聚合结果
    comm_nodes: dict[int, list[str]] = defaultdict(list)
    for node, comm_id in community.items():
        comm_nodes[comm_id].append(node)

    # 将孤立单节点社区合并到最近邻社区（避免产生大量单节点社区）
    singleton_ids = [cid for cid, nids in comm_nodes.items() if len(nids) == 1]
    if singleton_ids and len(comm_nodes) > len(singleton_ids):
        # 找到最大的非单节点社区作为合并目标
        largest_comm = max(
            (cid for cid, nids in comm_nodes.items() if len(nids) > 1),
            key=lambda cid: len(comm_nodes[cid]),
            default=None,
        )
        if largest_comm is not None:
            for scid in singleton_ids:
                node_id = comm_nodes[scid][0]
                # 优先合并到有邻居的社区
                nbr_comms = [community[nbr] for nbr in adj.get(node_id, {}) if community[nbr] != scid]
                target = nbr_comms[0] if nbr_comms else largest_comm
                comm_nodes[target].append(node_id)
                del comm_nodes[scid]

    # 重新编号
    communities: dict[str, dict] = {}
    for new_id, (_, node_ids) in enumerate(comm_nodes.items()):
        labels = [
            graph["nodes"][nid]["label"]
            for nid in node_ids
            if nid in graph["nodes"]
        ]
        communities[str(new_id)] = {
            "nodes": node_ids,
            "key_entities": labels[:10],
            "summary": "",  # 由 LLM 后续填充
        }

    graph["communities"] = communities
    logger.info(f"Louvain 社区聚类完成：{len(communities)} 个社区，共 {len(nodes)} 个节点")
    return graph


def update_community_summary(
    graph: dict[str, Any],
    comm_id: str,
    summary: str,
    community_name: str = "",
    key_entities: list[str] | None = None,
) -> None:
    """将 community_summary_prompt 的 LLM 输出写回图谱"""
    if "communities" not in graph or comm_id not in graph["communities"]:
        return
    graph["communities"][comm_id]["summary"] = summary
    if community_name:
        graph["communities"][comm_id]["community_name"] = community_name
    if key_entities:
        graph["communities"][comm_id]["key_entities"] = key_entities


# ============================================================
# 图谱持久化
# ============================================================

def save_entity_graph(db_id: str, graph: dict[str, Any]) -> str:
    path = _graph_path(db_id)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(graph, f, ensure_ascii=False, indent=2)
    logger.info(f"图谱已保存：{path}（{graph['stats'].get('node_count', 0)} 节点，{graph['stats'].get('edge_count', 0)} 边）")
    return path


def load_entity_graph(db_id: str) -> dict[str, Any] | None:
    path = _graph_path(db_id)
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"加载图谱失败 {db_id}: {e}")
        return None


def graph_summary(graph: dict[str, Any]) -> dict[str, Any]:
    if not graph:
        return {"node_count": 0, "edge_count": 0, "paper_count": 0, "node_type_count": {}}
    return graph.get("stats", {})


# ============================================================
# GraphRAG 三级检索重排
# ============================================================

def rerank_chunks_by_entity_graph(
    chunks: list[dict[str, Any]],
    graph: dict[str, Any],
    query_text: str,
    top_k: int,
    search_type: str = "local",
) -> list[dict]:
    """
    GraphRAG 三级检索重排。

    search_type:
        "local"     — 围绕与查询实体直接相连的子图打分
        "community" — 利用社区摘要匹配，提升所在社区节点的分数
        "global"    — 全图传播（多跳），适合跨领域总结
    """
    if not chunks or not graph:
        return chunks[:top_k]

    nodes = graph.get("nodes", {})
    edges = graph.get("edges", [])
    paper_entities = graph.get("paper_entities", {})
    communities = graph.get("communities", {})
    query_tokens = set(_tokenize(query_text))

    # ---- 构建邻接表 ----
    adjacency: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for edge in edges:
        s, t, w = edge.get("source"), edge.get("target"), float(edge.get("weight", 1.0))
        if s and t:
            adjacency[s].append((t, w))
            adjacency[t].append((s, w))

    # ---- 种子分数（别名 + token overlap） ----
    seed_scores = _extract_query_entity_seeds(query_text, graph)

    # ---- 社区分数（community search） ----
    community_boost: dict[str, float] = {}
    if search_type in ("community", "global") and communities:
        for comm_id, comm in communities.items():
            comm_summary = comm.get("summary", "")
            comm_tokens = set(_tokenize(comm_summary))
            if not comm_tokens:
                comm_tokens = set(_tokenize(" ".join(comm.get("key_entities", []))))
            overlap = len(query_tokens & comm_tokens) / max(len(query_tokens), 1) if query_tokens else 0.0
            if overlap > 0:
                for nid in comm.get("nodes", []):
                    community_boost[nid] = max(community_boost.get(nid, 0.0), overlap * 0.8)

    # ---- 图传播 ----
    hops = 3 if search_type == "global" else 1
    alpha = float(config.get("graphrag.seed_alpha") or 0.55)

    scores: dict[str, float] = dict(seed_scores)
    # 叠加社区 boost
    for nid, boost in community_boost.items():
        scores[nid] = scores.get(nid, 0.0) + boost

    for _ in range(max(hops, 1)):
        next_scores = dict(scores)
        for node_id, neighs in adjacency.items():
            if not neighs:
                continue
            total_w = sum(w for _, w in neighs) or 1.0
            propagated = sum(scores.get(n, 0.0) * w for n, w in neighs) / total_w
            seed = seed_scores.get(node_id, 0.0)
            next_scores[node_id] = alpha * seed + (1 - alpha) * propagated
        scores = next_scores

    # ---- 给 chunks 打分 ----
    ranked = []
    for chunk in chunks:
        vec_score = float(chunk.get("score", 0.0) or 0.0)
        metadata = chunk.get("metadata", {}) or {}
        content_tokens = set(_tokenize(chunk.get("content", "")))
        lexical_score = (
            len(query_tokens & content_tokens) / max(len(query_tokens), 1)
            if query_tokens else 0.0
        )

        graph_score = 0.0
        graph_score_count = 0
        paper_id_raw = str(metadata.get("paper_id", "")).strip()
        if paper_id_raw and paper_id_raw in paper_entities:
            ent_scores = [scores.get(eid, 0.0) for eid in paper_entities[paper_id_raw]]
            if ent_scores:
                # 取平均而非求和，避免实体数量多的论文分数虚高
                graph_score += sum(ent_scores) / len(ent_scores)
                graph_score_count += 1

        # 额外：方法名直接命中
        method_name = str(metadata.get("methodology_name", "")).strip()
        if method_name:
            s = scores.get(_entity_id("Method", method_name), 0.0)
            if s > 0:
                graph_score += s
                graph_score_count += 1

        core_problem = str(metadata.get("core_problem", "")).strip()
        if core_problem:
            s = scores.get(_entity_id("Task", core_problem[:100]), 0.0)
            if s > 0:
                graph_score += s
                graph_score_count += 1

        # 归一化到 [0, 1]
        if graph_score_count > 0:
            graph_score = min(graph_score / graph_score_count, 1.0)

        # 三分量融合
        final_score = 0.45 * vec_score + 0.40 * graph_score + 0.15 * lexical_score
        ranked.append({
            **chunk,
            "graph_score": graph_score,
            "lexical_score": lexical_score,
            "final_score": final_score,
            "search_type": search_type,
        })

    ranked.sort(key=lambda x: x.get("final_score", 0.0), reverse=True)
    return ranked[:top_k]


def get_community_context(graph: dict[str, Any], query_text: str, top_n: int = 3) -> str:
    """
    为 GraphRAG 查询提取最相关的社区摘要文本，用于拼入 LLM 上下文。
    """
    communities = graph.get("communities", {})
    if not communities:
        return ""

    query_tokens = set(_tokenize(query_text))
    scored: list[tuple[float, str, str]] = []

    for comm_id, comm in communities.items():
        summary = comm.get("summary", "")
        comm_name = comm.get("community_name", f"Community {comm_id}")
        if not summary:
            summary = "Key entities: " + ", ".join(comm.get("key_entities", []))
        comm_tokens = set(_tokenize(summary))
        overlap = len(query_tokens & comm_tokens) / max(len(query_tokens), 1) if query_tokens else 0.0
        scored.append((overlap, comm_name, summary))

    scored.sort(reverse=True)
    parts = []
    for _, name, summary in scored[:top_n]:
        if summary:
            parts.append(f"[Community: {name}]\n{summary}")

    return "\n\n".join(parts)


def get_local_subgraph_context(graph: dict[str, Any], query_text: str, max_hops: int = 2) -> str:
    """
    提取与查询最相关实体的局部子图，格式化为文本供 LLM 推理。
    """
    seed_scores = _extract_query_entity_seeds(query_text, graph)
    if not seed_scores:
        return ""

    nodes = graph.get("nodes", {})
    edges = graph.get("edges", [])

    # 取 top-5 种子节点
    top_seeds = sorted(seed_scores.items(), key=lambda x: x[1], reverse=True)[:5]
    seed_ids = {nid for nid, _ in top_seeds}

    # BFS 扩展 max_hops 跳
    visited = set(seed_ids)
    frontier = set(seed_ids)
    for _ in range(max_hops):
        next_frontier: set[str] = set()
        for edge in edges:
            s, t = edge["source"], edge["target"]
            if s in frontier and t not in visited:
                next_frontier.add(t)
            elif t in frontier and s not in visited:
                next_frontier.add(s)
        visited |= next_frontier
        frontier = next_frontier
        if not frontier:
            break

    # 收集相关边
    subgraph_edges = [
        e for e in edges
        if e["source"] in visited and e["target"] in visited
    ]

    if not subgraph_edges:
        return ""

    lines = ["[Local Subgraph]"]
    for e in subgraph_edges[:30]:  # 最多 30 条边
        src_label = nodes.get(e["source"], {}).get("label", e["source"])
        dst_label = nodes.get(e["target"], {}).get("label", e["target"])
        lines.append(f"  {src_label} --[{e['type']}]--> {dst_label}")

    return "\n".join(lines)


# ============================================================
# 内部工具
# ============================================================

def _empty_graph(db_id: str) -> dict[str, Any]:
    return {
        "db_id": db_id,
        "nodes": {},
        "edges": [],
        "paper_entities": {},
        "entity_aliases": {},
        "communities": {},
        "stats": {},
    }


def _update_stats(graph: dict[str, Any]) -> None:
    type_count: dict[str, int] = {}
    for node in graph["nodes"].values():
        t = node.get("type", "Unknown")
        type_count[t] = type_count.get(t, 0) + 1
    graph["stats"] = {
        "node_count": len(graph["nodes"]),
        "edge_count": len(graph["edges"]),
        "node_type_count": type_count,
        "paper_count": len(graph["paper_entities"]),
        "community_count": len(graph.get("communities", {})),
    }


def _extract_query_entity_seeds(query_text: str, graph: dict[str, Any]) -> dict[str, float]:
    """别名精确匹配 + token overlap 两阶段种子提取"""
    query_norm = _normalize_text(query_text)
    query_tokens = set(_tokenize(query_norm))
    aliases = graph.get("entity_aliases", {})
    nodes = graph.get("nodes", {})
    seeds: dict[str, float] = {}

    # 阶段 1：别名短语命中
    for alias, node_id in aliases.items():
        if alias and alias in query_norm:
            node_type = nodes.get(node_id, {}).get("type", "")
            seeds[node_id] = max(seeds.get(node_id, 0.0), 1.0 * _type_boost(node_type))

    # 阶段 2：token overlap 补充
    for node_id, node in nodes.items():
        label_tokens = set(_tokenize(node.get("norm_label", "")))
        if not label_tokens:
            continue
        overlap = len(query_tokens & label_tokens) / max(len(query_tokens), 1) if query_tokens else 0.0
        if overlap > 0:
            seeds[node_id] = max(seeds.get(node_id, 0.0), overlap * _type_boost(node.get("type", "")))

    return seeds
