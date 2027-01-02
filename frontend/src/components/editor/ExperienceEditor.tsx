import { useState } from "react";
import { AvatarStage } from "../AvatarStage";
import type { ChatExperience, SpeechMode } from "../../api";

const initial: ChatExperience = {
  modes: ["Text"], default_mode: "Text", allow_switch: false, captions: "synchronized",
  microphone: false, input_language: "auto", vad: true, voice: "af_heart", speed: 1, avatar_preset: "portrait",
};
const choices: SpeechMode[] = ["Text", "Audio", "Avatar", "Voice"];

export function ExperienceEditor({ value, change, readOnly }: {
  value?: ChatExperience; change: (value?: ChatExperience) => void; readOnly: boolean;
}) {
  const [preview, setPreview] = useState(false);
  const update = (patch: Partial<ChatExperience>) => change({ ...initial, ...value, ...patch });
  const spoken = value?.modes.some(m => m !== "Text");
  return <section>
    <h3>Chat experience</h3>
    <fieldset style={{ minWidth: 0 }} className="stack tight" disabled={readOnly}>
      <label><input type="checkbox" checked={!!value} onChange={e => change(e.target.checked ? initial : undefined)} /> Publish chat settings</label>
      {!value ? <p className="field-help">Uses instance settings and starts in Text.</p> : <>
        <span className="field-label">Available modes</span>
        <div className="row" style={{ flexWrap: "wrap" }}>{choices.map(m =>
          <label key={m}><input type="checkbox" checked={value.modes.includes(m)}
            disabled={value.modes.length === 1 && value.modes[0] === m}
            onChange={e => {
              const modes = e.target.checked ? [...value.modes, m] : value.modes.filter(x => x !== m);
              update({ modes, default_mode: modes.includes(value.default_mode) ? value.default_mode : modes[0],
                microphone: modes.includes("Voice") || value.microphone });
            }} /> {m}</label>)}</div>
        <label className="field">Start in
          <select value={value.default_mode} onChange={e => update({ default_mode: e.target.value as SpeechMode })}>
            {value.modes.map(m => <option key={m}>{m}</option>)}
          </select>
        </label>
        {value.modes.length > 1 && <label><input type="checkbox" checked={value.allow_switch}
          onChange={e => update({ allow_switch: e.target.checked })} /> Allow mode switching</label>}
        <label><input type="checkbox" checked={value.microphone} disabled={value.modes.includes("Voice")}
          onChange={e => update({ microphone: e.target.checked })} /> Enable push-to-talk</label>
        {value.microphone && <label>Spoken language
          <select value={value.input_language ?? "auto"}
            onChange={e => update({ input_language: e.target.value as ChatExperience["input_language"] })}>
            <option value="auto">Detect automatically</option>
            <option value="en">English</option>
            <option value="fr">French</option>
          </select>
        </label>}
        {value.microphone && <label><input type="checkbox" checked={value.vad} onChange={e => update({ vad: e.target.checked })} /> Filter silence</label>}
        {value.modes.includes("Voice") && <p className="field-help">Voice sends on release. Other modes create editable drafts.</p>}
        {spoken && <>
          <label className="field">Show reply
            <select value={value.captions} onChange={e => update({ captions: e.target.value as ChatExperience["captions"] })}>
              <option value="synchronized">Phrase by phrase with speech</option><option value="immediate">Immediately</option>
            </select>
          </label>
          <label className="field">Kokoro voice
            <select value={value.voice} onChange={e => update({ voice: e.target.value as ChatExperience["voice"] })}>
              <option value="af_heart">Heart</option><option value="af_bella">Bella</option><option value="am_adam">Adam</option>
            </select>
          </label>
          <label className="field">Speed {value.speed}×
            <input type="range" min="0.5" max="2" step="0.1" value={value.speed} onChange={e => update({ speed: Number(e.target.value) })} />
          </label>
        </>}
        {value.modes.includes("Avatar") && <label className="field">Avatar
          <select value={value.avatar_preset} onChange={e => update({ avatar_preset: e.target.value as ChatExperience["avatar_preset"] })}>
            <option value="portrait">Portrait · close</option><option value="relaxed">Relaxed · upper body</option>
          </select>
        </label>}
        {value.modes.includes("Avatar") && <>
          <button type="button" className="small" aria-expanded={preview} onClick={() => setPreview(!preview)}>
            {preview ? "Close preview" : "Preview avatar"}
          </button>
          {preview && <AvatarStage preset={value.avatar_preset} />}
        </>}
        <p className="field-help"> {value.default_mode} opens first. {spoken && "Kokoro speech. "}
          {value.microphone && "Faster-Whisper input. "}{value.modes.includes("Avatar") && "Browser 3D. "}
          Bind and test services on the instance. Text remains available on failure.</p>
      </>}
    </fieldset>
  </section>;
}
