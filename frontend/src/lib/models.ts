// The declared models, loaded once and shared (config fields marked x-model pick from them).
import { useEffect, useState } from "react";
import { api, type AIModel, type JSONSchema } from "../api";

let cache: Promise<AIModel[]> | null = null;

export function loadModels(fresh = false): Promise<AIModel[]> {
  if (!cache || fresh) cache = api.get<AIModel[]>("/models").catch((e) => { cache = null; throw e; });
  return cache;
}

export function useModels(): AIModel[] | null {
  const [models, setModels] = useState<AIModel[] | null>(null);
  useEffect(() => {
    let live = true;
    loadModels().then((m) => live && setModels(m)).catch(() => live && setModels([]));
    return () => { live = false; };
  }, []);
  return models;
}

/** "chat" | "embedding" when this config field names a declared model. */
export function modelKind(schema: JSONSchema | null | undefined): string | null {
  if (!schema) return null;
  for (const s of [schema, ...((schema.anyOf as JSONSchema[]) ?? []), ...((schema.oneOf as JSONSchema[]) ?? [])]) {
    if (s && typeof s === "object" && s["x-model"]) return s["x-model"] as string;
  }
  return null;
}
