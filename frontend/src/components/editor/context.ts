import { createContext, useContext } from "react";
import type { GraphNode, Issue, NodeRun, Service } from "../../api";

export interface EditorCtx {
  services: Map<string, Service>;
  issuesByNode: Map<string, Issue[]>;
  readOnly: boolean;
  /** Set on the run page: the state of each node in that run. */
  runState?: Map<string, NodeRun>;
}

export const EditorContext = createContext<EditorCtx>({ services: new Map(), issuesByNode: new Map(), readOnly: true });
export const useEditor = () => useContext(EditorContext);

/** React Flow node data: the workflow node itself (its position lives on the RF node). */
export type NodeData = { node: GraphNode };
