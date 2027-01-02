import { useLayoutEffect, useRef, useState } from "react";
import type { ChatExperience } from "../api";
import { loadAvatar } from "./avatar";
import type { Player } from "./speech";

/** The workflow preview and live chat share the same renderer and cleanup. */
export function AvatarStage({ player, preset }: { player?: Player; preset?: ChatExperience["avatar_preset"] }) {
  const [renderState, setRenderState] = useState("");
  const container = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (!container.current) return;
    const host = document.createElement("div");
    host.style.cssText = "width:100%;height:100%;position:relative";
    container.current.append(host);
    let cancelled = false;
    let dispose: (() => void) | undefined;
    setRenderState("Loading avatar…");
    const ready = loadAvatar(host, () => cancelled, preset).then(driver => {
      if (!driver) return;
      if (cancelled) return driver.dispose();
      if (player) player.avatar = driver;
      dispose = () => { if (player) player.avatar = undefined; driver.dispose(); };
      setRenderState("");
    }).catch(() => {
      if (!cancelled) {
        host.remove();
        setRenderState(player ? "Avatar unavailable. Audio and text are still available." : "Avatar unavailable.");
      }
    });
    if (player) player.avatarReady = ready;
    return () => {
      cancelled = true;
      if (player?.avatarReady === ready) player.avatarReady = undefined;
      dispose?.();
      host.remove();
    };
  }, [player, preset]);

  const height = player ? "min(36dvh, 340px)" : 210;
  return <>
    {renderState.startsWith("Avatar unavailable") && <span role="status" className="small-text">{renderState}</span>}
    <div ref={container} aria-busy={renderState === "Loading avatar…"} style={{ height: renderState.startsWith("Avatar unavailable") ? 0 : height, overflow: "hidden" }} />
  </>;
}
