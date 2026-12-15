// The registered services, loaded once and shared (agent tool fields, marked x-services, pick from them).
import { useEffect, useState } from "react";
import { api, type JSONSchema, type ServiceSummary } from "../api";

let cache: Promise<ServiceSummary[]> | null = null;

export function useServices(): ServiceSummary[] | null {
  const [list, setList] = useState<ServiceSummary[] | null>(null);
  useEffect(() => {
    let live = true;
    if (!cache) cache = api.get<ServiceSummary[]>("/services").catch((e) => { cache = null; throw e; });
    cache.then((s) => live && setList(s)).catch(() => live && setList([]));
    return () => { live = false; };
  }, []);
  return list;
}

/** A config field listing services an agent may call. */
export function isServiceList(schema: JSONSchema | null | undefined): boolean {
  return !!schema && !!schema["x-services"];
}
