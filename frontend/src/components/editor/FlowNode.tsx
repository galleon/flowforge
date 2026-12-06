import { Handle, Position, type Node, type NodeProps } from "@xyflow/react";
import { memo } from "react";
import { isRequired, properties } from "../../lib/schema";
import { ModeBadge, StatusBadge } from "../ui";
import { useEditor, type NodeData } from "./context";

export type FFNode = Node<NodeData, "service">;

export const FlowNode = memo(function FlowNode({ data, selected }: NodeProps<FFNode>) {
  const { services, issuesByNode, runState } = useEditor();
  const run = runState?.get(data.node.id);
  const n = data.node;
  const svc = services.get(n.service_id);
  const issues = issuesByNode.get(n.id) ?? [];
  const errors = issues.filter((i) => i.level === "error").length;
  const warnings = issues.length - errors;
  const inputs = properties(svc?.manifest.input_schema);

  return (
    <div className={`ff-node ${selected ? "selected" : ""} ${errors && !run ? "has-error" : ""} ${run ? `run-${run.status}` : ""}`}>
      <Handle type="target" position={Position.Left} />
      <div className="ff-node-head">
        <span className="title" title={n.label || n.id}>{n.label || n.id}</span>
        {errors > 0 && <span className="badge err" title={`${errors} error(s)`}>{errors}</span>}
        {warnings > 0 && <span className="badge warn" title={`${warnings} warning(s)`}>{warnings}</span>}
        {run ? <StatusBadge status={run.status} attempt={run.attempt} /> : svc && <ModeBadge mode={svc.mode} />}
      </div>
      <div className="ff-node-sub">
        {n.label ? `${n.id} · ` : ""}{svc ? `${svc.name}@${svc.version}` : <span style={{ color: "var(--err)" }}>{n.service ?? "missing service"}</span>}
      </div>
      {inputs.length > 0 && (
        <div className="ff-node-inputs">
          {inputs.map(([name]) => {
            const expr = n.inputs[name]?.trim();
            const req = isRequired(svc?.manifest.input_schema, name);
            return (
              <div key={name} className="ff-node-input">
                <span className="k">{name}{req && <span className="req">*</span>}</span>
                <span className={`v ${expr ? "" : req ? "unset missing" : "unset"}`} title={expr}>{expr || "not mapped"}</span>
              </div>
            );
          })}
        </div>
      )}
      {run?.status === "running" && (
        <div className="ff-node-progress"><div style={{ width: `${Math.round((run.progress ?? 0) * 100)}%` }} /></div>
      )}
      <Handle type="source" position={Position.Right} />
    </div>
  );
});
