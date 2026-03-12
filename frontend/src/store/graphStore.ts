import { create } from 'zustand';
import type { Node, Edge } from 'reactflow';
import type { EntityGraph, GraphNode } from '@/types';
import { knowledgeApi } from '@/lib/api';
import { getNodeColor } from '@/lib/utils';

interface GraphState {
  dbId: string | null;
  rawGraph: EntityGraph | null;
  nodes: Node[];
  edges: Edge[];
  selectedNode: GraphNode | null;
  isLoading: boolean;
  error: string | null;

  fetchGraph: (db_id: string) => Promise<void>;
  selectNode: (node: GraphNode | null) => void;
  clearGraph: () => void;
}

/** Simple force-layout seed: arrange nodes in a circle */
function layoutNodes(rawNodes: Record<string, GraphNode>): Node[] {
  const nodeList = Object.values(rawNodes);
  const total = nodeList.length;
  const radius = Math.max(200, total * 30);

  return nodeList.map((n, i) => {
    const angle = (2 * Math.PI * i) / total;
    return {
      id: n.id,
      type: 'graphNode',
      position: {
        x: radius * Math.cos(angle) + radius,
        y: radius * Math.sin(angle) + radius,
      },
      data: {
        label: n.label,
        nodeType: n.type,
        color: getNodeColor(n.type),
        raw: n,
      },
    };
  });
}

function buildEdges(rawEdges: EntityGraph['edges']): Edge[] {
  return rawEdges.map((e, i) => ({
    id: `edge-${i}`,
    source: e.source,
    target: e.target,
    label: e.type,
    type: 'smoothstep',
    animated: e.type === 'USES_METHOD',
    style: { stroke: '#64748b', strokeWidth: 1.5 },
    labelStyle: { fontSize: 10, fill: '#94a3b8' },
    data: { weight: e.weight },
  }));
}

export const useGraphStore = create<GraphState>((set) => ({
  dbId: null,
  rawGraph: null,
  nodes: [],
  edges: [],
  selectedNode: null,
  isLoading: false,
  error: null,

  fetchGraph: async (db_id) => {
    set({ isLoading: true, error: null, dbId: db_id });
    try {
      const res = await knowledgeApi.getEntityGraph(db_id);
      if (!res.graph) {
        set({ rawGraph: null, nodes: [], edges: [], isLoading: false });
        return;
      }
      const graph = res.graph;
      const nodes = layoutNodes(graph.nodes);
      const edges = buildEdges(graph.edges);
      set({ rawGraph: graph, nodes, edges });
    } catch (e) {
      set({ error: String(e) });
    } finally {
      set({ isLoading: false });
    }
  },

  selectNode: (node) => set({ selectedNode: node }),

  clearGraph: () =>
    set({ rawGraph: null, nodes: [], edges: [], selectedNode: null, dbId: null }),
}));
