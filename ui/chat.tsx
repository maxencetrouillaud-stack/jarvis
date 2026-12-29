import React, { useEffect, useRef, useState } from "react";
import { api, AppState, chatStream, Conversation, Message, shortModel } from "./api";
import { Icon, Markdown, ModelSelect, Orb, Phase } from "./common";
import { Artifact, ArtifactViewer, ImageTile, Resource, Selection, useEvents, useResources, WebSources } from "./studio";
import { norm, SentenceStream, Voice, voiceSupport, VState } from "./voice";

const NAV: [string, string, string][] = [["memoire", "memory", "la mémoire"], ["reglages", "settings", "les réglages"],
  ["parametres", "settings", "les paramètres"], ["modeles", "models", "les modèles"], ["navigateur", "browser", "le navigateur"],
  ["conversation", "chat", "la conversation"]];
const VLABEL: Record<VState, string> = { off: "", standby: "En veille — dites le mot-clé", listening: "Je vous écoute", thinking: "Je réfléchis",
  speaking: "Je parle — parlez pour m'interrompre", error: "Micro indisponible" };

interface Props {
  state: AppState; active: boolean; setPhase: (p: Phase) => void; phase: Phase;
  toast: (t: string, kind?: string) => void; refreshState: () => void; goModels: () => void;
  jump: { id: string; n: number } | null; newChat: { n: number } | null;
  setState: (s: AppState) => void; go: (view: string) => void;
  ask: { text: string; n: number; tool?: string; tab_id?: string } | null;
  openUrl: (u: string) => void;
  title?: string;                                   // titre du chat courant (liste de gauche, dans main.tsx)
  onCurrentChange: (id: string | null) => void;     // pour surligner le chat dans la colonne de gauche
  onConvsChanged: () => void;                       // pour rafraîchir la liste des chats à gauche
}
type PanelItem = { kind: "artifact" | "image"; id: number; title: string };
export function ChatView({ state, active, setPhase, phase, toast, refreshState, goModels, jump, newChat, setState, go, ask, openUrl, title, onCurrentChange, onConvsChanged }: Props) {
  const [current, setCurrentState] = useState<string | null>(null);
  const setCurrent = (id: string | null) => { setCurrentState(id); onCurrentChange(id); };
  const [messages, setMessages] = useState<Message[]>([]);
  const [input, setInput] = useState("");
  const [model, setModel] = useState("");
  const [busy, setBusy] = useState(false);
  const abort = useRef<AbortController | null>(null);
  const scroller = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const box = useRef<HTMLTextAreaElement>(null);
  const [vstate, setVstate] = useState<VState>("off");
  const [vinfo, setVinfo] = useState("");
  const [heard, setHeard] = useState("");
  const [bars, setBars] = useState<number[]>([]);
  const voice = useRef<Voice | null>(null);
  const live = useRef<any>({});
  const [panel, setPanel] = useState<{ open: boolean; items: PanelItem[]; active: number }>({ open: false, items: [], active: 0 });
  const [wsCount, setWsCount] = useState(0);
  const activeItem = panel.open ? panel.items[panel.active] : undefined;
  const openItem = (it: PanelItem) => setPanel((p) => {
    const i = p.items.findIndex((x) => x.kind === it.kind && x.id === it.id);
    if (i >= 0) return { open: true, items: p.items.map((x, k) => (k === i ? { ...x, title: it.title || x.title } : x)), active: i };
    return { open: true, items: [...p.items, it].slice(-8), active: Math.min(p.items.length, 7) };
  });
  const closeItem = (i: number) => setPanel((p) => {
    const items = p.items.filter((_, k) => k !== i);
    return { open: items.length > 0 && p.open, items, active: Math.max(0, Math.min(p.active, items.length - 1)) };
  });
  const loadWorkspace = async (cid: string) => {
    try {
      const w = await api("GET", `/api/conversations/${cid}/workspace`);
      setWsCount((w.artifacts?.length || 0) + (w.images?.length || 0));
      return w;
    } catch { return null; }
  };
  const S = state.settings as any;
  const hasModels = state.providers.some((p) => p.models.length);
  const name = state.settings.assistant_name || "Milo";

  const loadConvs = () => onConvsChanged();
  useEffect(() => { if (active) box.current?.focus(); }, [active, current]);
  useEffect(() => {
    const el = scroller.current;
    if (el && stick.current) el.scrollTop = el.scrollHeight;
  }, [messages]);

  const open = async (id: string) => {
    if (busy) return;
    try {
      const c = await api<Conversation>("GET", `/api/conversations/${id}`);
      setCurrent(id);
      setMessages(c.messages || []);
      setPanel({ open: false, items: [], active: 0 });
      loadWorkspace(id);
      stick.current = true;
    } catch (e: any) { toast(e.message, "error"); }
  };

  useEffect(() => { if (jump) open(jump.id); }, [jump]);

  const fresh = () => { if (!busy) { setCurrent(null); setMessages([]); setWsCount(0); setPanel({ open: false, items: [], active: 0 }); } };
  useEffect(() => { if (newChat) fresh(); }, [newChat]);   // bouton « Nouveau chat » de la colonne de gauche

  const patchLast = (fn: (m: Message) => Message) =>
    setMessages((ms) => ms.map((m, i) => (i === ms.length - 1 ? fn(m) : m)));

  const send = async (override?: string, viaVoice = false, extra: { tool?: string; tab_id?: string; selection?: Selection | null; artifact_id?: number } = {}) => {
    const text = (override ?? input).trim();
    const v = viaVoice ? voice.current : null;
    if (!text || busy) { v?.endReply(); return; }
    if (!hasModels) {
      toast("Aucun modèle n'est connecté. Ouvrez Modèles, à gauche.", "error");
      if (v) { v.beginReply(); if (S.voice_speak) v.speak("Aucun modèle n'est connecté."); v.endReply(); }
      return;
    }
    const talk = !!v && S.voice_speak;
    const sentences = new SentenceStream();
    v?.beginReply();
    setBusy(true);
    if (override === undefined) setInput("");
    stick.current = true;
    let cid = current;
    try {
      if (!cid) {
        cid = (await api<Conversation>("POST", "/api/conversations", {})).id;
        setCurrent(cid);
      }
    } catch (e: any) { toast(e.message, "error"); setBusy(false); setInput(text); return; }

    setMessages((ms) => [...ms, { role: "user", content: text, meta: {} },
      { role: "assistant", content: "", meta: {}, pending: true, status: "Réflexion…" }]);
    setPhase("thinking");
    const ctl = new AbortController();
    abort.current = ctl;
    let finished = false; // la réponse est terminée ; le flux peut rester ouvert pour la mise en mémoire
    try {
      const artifactId = extra.artifact_id ?? (activeItem?.kind === "artifact" ? activeItem.id : null);
      await chatStream({ conversation_id: cid!, message: text, model: model || "auto", deep: false, artifact_id: artifactId,
        selection: extra.selection || null, tool: extra.tool || null, tab_id: extra.tab_id || null }, (ev) => {
        if (ev.type === "meta") {
          patchLast((m) => ({ ...m, model: ev.model, status: "",
            meta: { ...m.meta, route: ev.route, route_label: ev.route_label, reason: ev.reason, memories: ev.memories, recalls: ev.recalls } }));
        } else if (ev.type === "status") {
          setPhase("thinking");
          patchLast((m) => ({ ...m, status: ev.text }));
        } else if (ev.type === "delta") {
          if (!v) setPhase("streaming");
          if (talk) sentences.push(ev.text).forEach((s) => v!.speak(s));
          patchLast((m) => ({ ...m, content: m.content + ev.text, status: "" }));
        } else if (ev.type === "verify") {
          patchLast((m) => ({ ...m, meta: { ...m.meta, verify: ev } }));
        } else if (ev.type === "mission") {
          // Plus d'UI missions : on ouvre seulement l'artefact produit, à droite.
          setPhase("thinking");
          if (ev.kind === "artifact" && ev.artifact_id) openItem({ kind: "artifact", id: ev.artifact_id, title: ev.title });
          if (ev.kind === "progress" || ev.kind === "status") patchLast((m) => ({ ...m, status: ev.text || m.status }));
        } else if (ev.type === "done") {
          patchLast((m) => ({ ...m, pending: false, status: "", id: ev.message_id, model: ev.model,
            content: m.content || ev.content || "", meta: ev.meta ? { ...m.meta, ...ev.meta } : m.meta }));
          if (ev.meta?.artifacts?.length || ev.meta?.images?.length) loadWorkspace(cid!);
          finished = true;
          abort.current = null;
          if (talk) sentences.flush().forEach((s) => v!.speak(s));
          if (v) v.endReply(); else setPhase("idle");
          setBusy(false);
          loadConvs();
        } else if (ev.type === "memories") {
          if (ev.saved?.length) {
            toast(`${ev.saved.length} souvenir${ev.saved.length > 1 ? "s" : ""} enregistré${ev.saved.length > 1 ? "s" : ""} : ${ev.saved.map((s: any) => s.content).join(" · ")}`, "memory");
          }
          if (ev.updated?.length) toast(`Souvenir mis à jour (l'ancienne version est gardée dans son historique) : ${ev.updated.map((s: any) => s.content).join(" · ")}`, "memory");
          if (ev.proposed?.length) toast(`${ev.proposed.length} mise${ev.proposed.length > 1 ? "s" : ""} à jour de souvenir à valider dans Mémoire : ${ev.proposed.map((s: any) => s.content).join(" · ")}`, "memory");
          if (ev.saved?.length || ev.updated?.length || ev.proposed?.length) refreshState();
        } else if (ev.type === "error" && !finished) {
          patchLast((m) => ({ ...m, pending: false, status: "", error: ev.message }));
          if (talk) v!.speak("Une erreur s'est produite. Le détail est affiché à l'écran.");
        }
      }, ctl.signal);
    } catch (e: any) {
      if (finished) { /* la réponse était déjà complète */ }
      else if (e.name === "AbortError") patchLast((m) => ({ ...m, pending: false, status: "", meta: { ...m.meta, reason: "interrompu" } }));
      else patchLast((m) => ({ ...m, pending: false, status: "", error: e.message }));
    } finally {
      if (!finished) {
        patchLast((m) => ({ ...m, pending: false, status: "" }));
        abort.current = null;
        setBusy(false);
        if (v) v.endReply(); else setPhase("idle");
      }
      loadConvs();
      refreshState();
    }
  };

  // ----- mode vocal -----
  const say = (t: string) => { const v = voice.current; if (!v) return; v.beginReply(); if (S.voice_speak) v.speak(t); v.endReply(); };
  const utterance = async (text: string) => {
    const n = norm(text);
    let m: RegExpMatchArray | null;
    if (/^nouvelle (conversation|discussion)$/.test(n)) { fresh(); say("Nouvelle conversation."); return; }
    if ((m = n.match(/^(?:ouvre|affiche|montre|va dans|va sur)(?: moi)? (?:la |le |les |l )?(.+)$/))) {
      const hit = NAV.find(([k]) => m![1] === k);
      if (hit) { go(hit[1]); say(`Voici ${hit[2]}.`); return; }
    }
    if (n === "mode silencieux" || n === "mode vocal") {
      const on = n === "mode vocal";
      try { setState(await api("POST", "/api/settings", { voice_speak: on })); } catch { /* réglage inchangé */ }
      toast(on ? "Réponses lues à voix haute." : "Mode silencieux : les réponses ne sont plus lues.");
      const v = voice.current; if (v) { v.beginReply(); if (on) v.speak("Mode vocal activé."); v.endReply(); }
      return;
    }
    live.current.send(text, true);
  };
  live.current = { send, utterance, S, busy };
  if (!voice.current) {
    voice.current = new Voice({
      cfg: () => { const s = live.current.S; return { wake: s.voice_wake_word, handsfree: s.voice_handsfree, bargeIn: s.voice_barge_in, voiceName: s.voice_name, rate: s.voice_rate, silenceMs: s.voice_silence_ms, followupS: s.voice_followup_s }; },
      onState: (s, info) => { setVstate(s); setVinfo(info || ""); },
      onHeard: setHeard,
      onUtterance: (t) => { setHeard(t); live.current.utterance(t); },
      onInterrupt: () => abort.current?.abort(),
      onLevels: setBars,
    });
  }
  useEffect(() => {
    setPhase(vstate === "listening" ? "listening" : vstate === "speaking" ? "speaking" : vstate === "thinking" ? "thinking" : vstate === "error" ? "error" : "idle");
  }, [vstate]);
  useEffect(() => { if (S.voice_handsfree && voiceSupport().stt && vstate === "off") voice.current!.start(false); }, [S.voice_handsfree]);
  useEffect(() => () => voice.current?.stop(), []);
  useEffect(() => { if (ask) send(ask.text, false, { tool: ask.tool, tab_id: ask.tab_id }); }, [ask]);
  useEvents((e) => {   // travail terminé hors du flux (fenêtre rechargée) : on recharge le fil, sans UI dédiée
    if (e.topic !== "mission" || e.kind !== "done" || !e.conv_id || e.conv_id !== current || busy) return;
    if (e.message_id && messages.some((m) => m.id === e.message_id)) return;   // déjà affichée par le flux
    api<Conversation>("GET", `/api/conversations/${e.conv_id}`).then((c) => { if (!live.current.busy) setMessages(c.messages || []); }).catch(() => {});
    loadWorkspace(e.conv_id);
  });
  const micClick = () => {
    const v = voice.current!;
    if (vstate === "off" || vstate === "error" || vstate === "standby") v.start(true);
    else if (vstate === "speaking" || vstate === "thinking") { v.cancelSpeech(); abort.current?.abort(); }
    else if (S.voice_handsfree) v.start(false);
    else v.stop();
  };
  const micTitle = vstate === "off" || vstate === "error" ? "Parler à " + name : vstate === "standby" ? "Écouter maintenant, sans le mot-clé"
    : vstate === "listening" ? (S.voice_handsfree ? "Revenir en veille" : "Couper le micro") : "Interrompre";

  const onKey = (e: React.KeyboardEvent) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) { e.preventDefault(); send(); }
  };

  return (
    <div className={`chat ${panel.open && activeItem ? "with-panel" : ""}`}>
      <section className="thread">
        {current && (
          <div className="thread-head">
            <span className="conv-name">{title || "Conversation"}</span>
            <span className="grow" />
            <button className={`btn ${panel.open ? "on" : ""}`} onClick={async () => {
              if (panel.open) { setPanel({ ...panel, open: false }); return; }
              if (panel.items.length) { setPanel({ ...panel, open: true }); return; }
              const w = await loadWorkspace(current);
              const items: PanelItem[] = [...(w?.artifacts || []).map((a: any) => ({ kind: "artifact", id: a.id, title: a.title })),
                ...(w?.images || []).slice(0, 4).map((r: any) => ({ kind: "image", id: r.id, title: r.title }))];
              if (!items.length) { toast("Aucun artefact ni image dans cette conversation pour l'instant."); return; }
              setPanel({ open: true, items, active: 0 });
            }} title="Artefacts et images de cette conversation"><Icon name="panel" size={15} /> Résultat{wsCount ? ` (${wsCount})` : ""}</button>
          </div>
        )}
        <div className="messages" ref={scroller}
          onScroll={(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80; }}>
          {messages.length === 0 ? (
            <div className="welcome">
              <Orb phase={phase} size={150} />
              <h1>{state.settings.user_name ? `Bonjour ${state.settings.user_name}.` : "Bonjour."}</h1>
              <p>{name} est prêt. {state.stats.memories > 0
                ? `${state.stats.memories} souvenir${state.stats.memories > 1 ? "s" : ""} en mémoire.`
                : "Sa mémoire est encore vide : elle se remplira au fil de vos échanges."}</p>
              {!hasModels && (
                <div className="notice warn">
                  <Icon name="warn" /> <span>Aucun modèle n'est connecté pour l'instant.</span>
                  <button className="btn" onClick={goModels}>Connecter un modèle</button>
                </div>
              )}
            </div>
          ) : messages.map((m, i) => <Bubble key={i} m={m} name={name} toast={toast} openUrl={openUrl}
            openItem={openItem} editImage={(r) => { setInput(`Modifie cette image (jarvis-image:${r.id}) : `); box.current?.focus(); }} />)}
        </div>

        {vstate !== "off" && (
          <div className={`voicebar v-${vstate}`} role="status" aria-live="polite">
            <Orb phase={vstate === "listening" ? "listening" : vstate === "speaking" ? "speaking" : vstate === "thinking" ? "thinking" : vstate === "error" ? "error" : "idle"} size={46} />
            <div className="voice-main">
              <b>{VLABEL[vstate]}{vstate === "standby" && <> « {S.voice_wake_word} »</>}</b>
              <span className="voice-heard">{vstate === "error" ? vinfo : heard || (vstate === "listening" ? "Parlez, je m'arrête quand vous avez fini votre phrase." : "")}</span>
            </div>
            <div className="voice-bars" aria-hidden="true">{(bars.length ? bars : Array(24).fill(0.04)).map((b, i) => <i key={i} style={{ height: `${Math.max(6, b * 100)}%` }} />)}</div>
            <button className="btn" onClick={() => voice.current!.stop()}>Arrêter le mode vocal</button>
          </div>
        )}
        <div className="composer">
          {activeItem?.kind === "artifact" && <div className="composer-ctx"><Icon name="artifact" size={13} /> Artefact ouvert : <b>{activeItem.title}</b> — vos demandes de modification s'y appliquent.</div>}
          <textarea ref={box} rows={1} value={input} placeholder={`Écrire à ${name}…  (Entrée pour envoyer, Maj+Entrée pour une nouvelle ligne)`}
            onChange={(e) => { setInput(e.target.value); e.target.style.height = "auto"; e.target.style.height = Math.min(e.target.scrollHeight, 220) + "px"; }}
            onKeyDown={onKey} aria-label="Message" />
          <div className="composer-bar">
            <ModelSelect providers={state.providers} only={state.settings.model_picker_providers} onlyModels={state.settings.model_picker_only_models} value={model} onChange={setModel}
              emptyLabel="Modèle par défaut" className="select compact" />
            <span className="grow" />
            <button className={`mic ${vstate !== "off" ? "on" : ""} m-${vstate}`} onClick={micClick} title={micTitle} aria-label={micTitle} aria-pressed={vstate !== "off"}
              disabled={!voiceSupport().stt}><Icon name="mic" size={18} /><span className="mic-ring" /></button>
            {busy ? (
              <button className="btn danger" onClick={() => abort.current?.abort()}><Icon name="stop" /> Interrompre</button>
            ) : (
              <button className="btn primary" onClick={() => send()} disabled={!input.trim()}><Icon name="send" /> Envoyer</button>
            )}
          </div>
        </div>
      </section>
      {panel.open && activeItem && (
        <aside className="wpanel" aria-label="Résultat : artefact ou image">
          <div className="wtabs">
            {panel.items.map((it, i) => (
              <div key={`${it.kind}${it.id}`} className={`wtab ${i === panel.active ? "on" : ""}`}>
                <button onClick={() => setPanel({ ...panel, active: i })} title={it.title}><Icon name={it.kind === "artifact" ? "artifact" : "image"} size={13} /><span>{it.title || `n° ${it.id}`}</span></button>
                <button className="icon-btn" aria-label="Fermer" onClick={() => closeItem(i)}><Icon name="x" size={12} /></button>
              </div>))}
            <span className="grow" />
            <button className="icon-btn" title="Masquer le panneau" aria-label="Masquer le panneau" onClick={() => setPanel({ ...panel, open: false })}><Icon name="panel" size={16} /></button>
          </div>
          {activeItem.kind === "artifact"
            ? <ArtifactViewer key={activeItem.id} id={activeItem.id} toast={toast} compact
                onAsk={(instruction, selection) => send(instruction, false, { artifact_id: activeItem.id, selection })} />
            : <PanelImage id={activeItem.id} toast={toast} onEdit={(r) => { setInput(`Modifie cette image (jarvis-image:${r.id}) : `); box.current?.focus(); }} />}
        </aside>
      )}
    </div>
  );
}

function PanelImage({ id, toast, onEdit }: { id: number; toast: (t: string, k?: string) => void; onEdit: (r: Resource) => void }) {
  const [list] = useResources([id]);
  const r = list[0];
  if (!r) return <p className="muted pad">Image introuvable.</p>;
  return (
    <div className="pimage">
      <img src={r.src} alt={r.title} />
      {r.meta?.prompt && <p className="muted small">« {r.meta.prompt} » — {r.meta.model}</p>}
      <ImageTile r={r} toast={toast} small onEdit={onEdit} />
    </div>
  );
}

function Creations({ m, toast, openItem, editImage }: { m: Message; toast: (t: string, k?: string) => void; openItem: (it: PanelItem) => void; editImage: (r: Resource) => void }) {
  const [imgs] = useResources(m.meta.images);
  const [arts, setArts] = useState<Artifact[]>([]);
  const key = (m.meta.artifacts || []).join(",");
  useEffect(() => {
    if (!key) { setArts([]); return; }
    Promise.all(key.split(",").map((id) => api<Artifact>("GET", `/api/artifacts/${id}`).catch(() => null))).then((xs) => setArts(xs.filter(Boolean) as Artifact[]));
  }, [key]);
  if (!imgs.length && !arts.length) return null;
  return (
    <div className="creations">
      {arts.map((a) => (
        <button key={a.id} className="acard" onClick={() => openItem({ kind: "artifact", id: a.id, title: a.title })}>
          <Icon name="artifact" size={20} /><span><b>{a.title}</b><i>{a.kind_label} · version {a.version}</i></span><em>Ouvrir</em>
        </button>))}
      {imgs.length > 0 && <div className="igrid chat">{imgs.map((r) => <ImageTile key={r.id} r={r} toast={toast} small
        onEdit={editImage} onOpen={(x) => openItem({ kind: "image", id: x.id, title: x.title })} />)}</div>}
    </div>
  );
}

function Bubble({ m, name, toast, openUrl, openItem, editImage }: { m: Message; name: string;
  toast: (t: string, k?: string) => void; openUrl: (u: string) => void; openItem: (it: PanelItem) => void; editImage: (r: Resource) => void }) {
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState(false);
  if (m.role === "user") return <div className="msg user"><div className="bubble">{m.content}</div></div>;
  const mems = m.meta.memories?.length || 0;
  const recalls = m.meta.recalls?.length || 0;
  const v = m.meta.verify;
  const details = (mems > 0 && typeof m.meta.memories![0] === "object") || recalls > 0 || !!(v && v.problemes?.length);
  return (
    <div className="msg assistant">
      <div className="msg-head">
        <span className="who">{name}</span>
        {m.model && <span className="tag" title={m.meta.reason}>{shortModel(m.model)}</span>}
        {mems > 0 && <span className="tag ghost">{mems} souvenir{mems > 1 ? "s" : ""} utilisé{mems > 1 ? "s" : ""}</span>}
        {v && (v.checked
          ? <span className={`tag ${v.ok ? "ok" : "warn"}`}>{v.ok ? "Vérifié" : v.corrected ? "Corrigé après vérification" : "Problèmes relevés"}</span>
          : <span className="tag ghost" title={v.note}>Non vérifié</span>)}
        {m.meta.reason === "interrompu" && <span className="tag warn">Interrompu</span>}
        {details && <button className="link" onClick={() => setOpen(!open)}>{open ? "Masquer le détail" : "Détail"}</button>}
      </div>
      {open && (
        <div className="trace">
          {mems > 0 && typeof m.meta.memories![0] === "object" && (
            <div><h4>Souvenirs transmis au modèle</h4>
              <ul>{m.meta.memories!.map((x: any) => <li key={x.id}><span className="cat">{x.category}</span> {x.content.slice(0, 220)}</li>)}</ul></div>
          )}
          {recalls > 0 && <div><h4>Anciennes conversations consultées</h4><ul>{m.meta.recalls!.map((r, i) => <li key={i}>{r.title}</li>)}</ul></div>}
          {v && v.problemes?.length > 0 && <div><h4>Problèmes relevés par le contrôle</h4><ul>{v.problemes.map((p, i) => <li key={i}>{p}</li>)}</ul></div>}
        </div>
      )}
      {m.content && <Markdown text={m.content} />}
      {!m.pending && <Creations m={m} toast={toast} openItem={openItem} editImage={editImage} />}
      {!m.pending && (m.meta.web_sources || []).length > 0 && <WebSources sources={m.meta.web_sources!} openUrl={openUrl}
        cited={new Set(Array.from(m.content.matchAll(/\[W(\d+)\]/g), (x) => +x[1]))} />}
      {m.status && <div className="status"><span className="dots"><i /><i /><i /></span>{m.status}</div>}
      {m.pending && !m.content && !m.status && <div className="status"><span className="dots"><i /><i /><i /></span></div>}
      {m.error && <div className="notice error"><Icon name="warn" /> <span>{m.error}</span></div>}
      {!m.pending && m.content && (
        <button className="link copy" onClick={() => {
          navigator.clipboard.writeText(m.content).then(() => { setCopied(true); setTimeout(() => setCopied(false), 1500); });
        }}><Icon name={copied ? "check" : "copy"} size={13} /> {copied ? "Copié" : "Copier"}</button>
      )}
    </div>
  );
}
