import React, { useEffect, useRef, useState } from "react";
import { api, download, TOKEN } from "./api";
import { Icon } from "./common";

/**
 * Éléments partagés de la conversation simple (0.9.0) :
 * flux d'événements, images affichées, sources web et visualiseur d'artefact
 * (panneau de droite du chat). Les anciennes vues Artefacts/Images/Projets/
 * Missions ont été retirées ; seul ce qui sert au chat et au navigateur reste ici.
 */
type Toast = (t: string, k?: string) => void;

export interface Resource {
  id: number; kind: string; title: string; src?: string; url?: string; mime?: string; saved: number; bytes: number;
  meta: any; project_id: number | null; conv_id?: string | null; created: number;
}
export interface Artifact {
  id: number; title: string; kind: string; kind_label: string; version: number; shown_version?: number; content?: string;
  versions?: { n: number; note: string; author: string; created: number; size: number }[];
  conv_id?: string | null; updated: number; created: number; sandbox_url?: string; images?: number[];
}
export type Ev = { id: number; topic: string; at: number; [k: string]: any };

// ------------------------------------------------------------------ flux d'événements (un seul pour toute l'interface)
const listeners = new Set<(e: Ev) => void>();
let started = false;
let lastId = -1;   // -1 : seulement les événements à venir

async function loop() {
  for (;;) {
    try {
      const r = await fetch(`/api/events?since=${lastId}`, { headers: { "X-Milo-Token": TOKEN } });
      if (!r.ok || !r.body) throw new Error(String(r.status));
      const reader = r.body.getReader();
      const dec = new TextDecoder();
      let buf = "";
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += dec.decode(value, { stream: true });
        let i: number;
        while ((i = buf.indexOf("\n\n")) >= 0) {
          const block = buf.slice(0, i);
          buf = buf.slice(i + 2);
          const data = block.split("\n").find((l) => l.startsWith("data: "));
          if (!data) continue;
          try {
            const ev = JSON.parse(data.slice(6));
            if (block.startsWith("event: hello")) { if (lastId < 0) lastId = ev.last; continue; }
            if (typeof ev.id === "number") lastId = ev.id;
            listeners.forEach((fn) => { try { fn(ev); } catch { /* un abonné défaillant n'arrête pas les autres */ } });
          } catch { /* bloc incomplet */ }
        }
      }
    } catch { /* coupure : on se reconnecte */ }
    await new Promise((res) => setTimeout(res, 1500));
  }
}

export function onEvent(fn: (e: Ev) => void) {
  listeners.add(fn);
  if (!started) { started = true; loop(); }
  return () => { listeners.delete(fn); };
}

/** S'abonne aux événements (la fonction la plus récente est toujours appelée). */
export function useEvents(fn: (e: Ev) => void) {
  const ref = useRef(fn);
  ref.current = fn;
  useEffect(() => onEvent((e) => ref.current(e)), []);
}

export function useResources(ids: number[] | undefined) {
  const [list, setList] = useState<Resource[]>([]);
  const key = (ids || []).join(",");
  useEffect(() => {
    if (!key) { setList([]); return; }
    api<Resource[]>("GET", `/api/resources?ids=${key}`).then(setList).catch(() => setList([]));
  }, [key]);
  return [list, setList] as const;
}

/** Vignette d'image affichée dans la conversation (télécharger, modifier, ouvrir à droite). */
export function ImageTile({ r, toast, onEdit, onOpen, small }: {
  r: Resource; toast: Toast;
  onEdit?: (r: Resource) => void; onOpen?: (r: Resource) => void; small?: boolean;
}) {
  return (
    <figure className={`itile ${small ? "small" : ""}`}>
      <button className="itile-img" onClick={() => onOpen?.(r)} title={r.meta?.prompt || r.title}>
        {r.src ? <img src={r.src} alt={r.title} loading="lazy" /> : <span className="muted">image indisponible</span>}
      </button>
      <figcaption>
        <span className="itile-title" title={r.meta?.prompt}>{r.title}</span>
        <span className="itile-actions">
          <button className="icon-btn" title="Télécharger" aria-label="Télécharger" onClick={() => r.src && download(r.src + "&dl=1", r.title + (r.mime === "image/jpeg" ? ".jpg" : ".png")).catch((e) => toast(e.message, "error"))}><Icon name="download" size={15} /></button>
          {onEdit && <button className="icon-btn" title="Modifier cette image" aria-label="Modifier" onClick={() => onEdit(r)}><Icon name="edit" size={15} /></button>}
        </span>
      </figcaption>
    </figure>
  );
}

/** Sources web d'une réponse ([W1]…) : un clic les ouvre dans le navigateur intégré. */
export function WebSources({ sources, cited, openUrl }: {
  sources: { n: number; url: string; title: string; excerpt: string; quotes?: number; provider?: string }[];
  cited: Set<number>; openUrl?: (u: string) => void;
}) {
  return (
    <div className="sources">
      <h4>Sources web</h4>
      {sources.map((s, i) => (
        <div key={s.url} className={`source web ${cited.has(i + 1) ? "" : "uncited"}`} title={s.excerpt}>
          <b>W{i + 1}</b>
          <span><button className="link" onClick={() => openUrl ? openUrl(s.url) : window.open(s.url, "_blank", "noopener")}>{s.title}</button>
            <i>{s.url.replace(/^https?:\/\//, "").slice(0, 60)}{s.quotes ? ` · ${s.quotes} citation${s.quotes > 1 ? "s" : ""} vérifiée${s.quotes > 1 ? "s" : ""}` : ""}{s.provider ? ` · ${s.provider}` : ""}</i></span>
        </div>
      ))}
    </div>
  );
}

// ------------------------------------------------------------------ visualiseur d'artefact (panneau de droite du chat)
export interface Selection { selector: string; tag: string; text: string; html: string }

/** Artefact affiché dans un cadre isolé (aperçu réel), avec code, versions, sélection d'élément, export.
 *  Toute modification demandée repasse par la conversation (onAsk). */
export function ArtifactViewer({ id, toast, onAsk, onClose, compact }: {
  id: number; toast: Toast; onClose?: () => void; compact?: boolean;
  onAsk: (instruction: string, selection: Selection | null) => void;
}) {
  const [a, setA] = useState<Artifact | null>(null);
  const [mode, setMode] = useState<"apercu" | "code">("apercu");
  const [version, setVersion] = useState<number | null>(null);   // null : dernière version
  const [code, setCode] = useState("");
  const [errors, setErrors] = useState<string[]>([]);
  const [picking, setPicking] = useState(false);
  const [sel, setSel] = useState<Selection | null>(null);
  const [ask, setAsk] = useState("");
  const [check, setCheck] = useState<any>(null);
  const [checking, setChecking] = useState(false);
  const [frameKey, setFrameKey] = useState(0);
  const frame = useRef<HTMLIFrameElement>(null);
  const box = useRef<HTMLDivElement>(null);

  const load = async (v: number | null = version) => {
    try {
      const x = await api<Artifact>("GET", `/api/artifacts/${id}${v ? `?v=${v}` : ""}`);
      setA(x); setCode(x.content || ""); setErrors([]); setFrameKey((k) => k + 1);
    } catch (e: any) { toast(e.message, "error"); }
  };
  useEffect(() => { setVersion(null); setSel(null); setCheck(null); load(null); }, [id]);

  // l'aperçu se met à jour dès qu'une nouvelle version existe
  useEvents((e) => {
    if (e.topic === "artifact" && e.artifact_id === id && version === null) load(null);
  });

  // messages de l'iframe isolée : erreurs JavaScript, élément sélectionné
  useEffect(() => {
    const on = (e: MessageEvent) => {
      if (!frame.current || e.source !== frame.current.contentWindow || !e.data || e.data.jarvis !== true) return;
      if (e.data.kind === "error") setErrors((xs) => xs.length > 20 ? xs : [...xs, String(e.data.message).slice(0, 300)]);
      if (e.data.kind === "selected") { setSel({ selector: e.data.selector, tag: e.data.tag, text: e.data.text, html: e.data.html }); setPicking(false); }
    };
    window.addEventListener("message", on);
    return () => window.removeEventListener("message", on);
  }, []);

  const pick = () => {
    const on = !picking;
    setPicking(on);
    setMode("apercu");
    frame.current?.contentWindow?.postMessage({ jarvis: "pick", on }, "*");
  };

  const submitAsk = (text = ask, selection = sel) => {
    const t = text.trim();
    if (!t) return;
    onAsk(t, selection); setAsk(""); setSel(null);
  };

  const saveCode = async () => {
    try {
      const x = await api<Artifact>("PATCH", `/api/artifacts/${id}`, { content: code, note: "modification manuelle du code" });
      setA(x); setVersion(null); setMode("apercu"); setFrameKey((k) => k + 1);
      toast(`Version ${x.version} enregistrée.`);
    } catch (e: any) { toast(e.message, "error"); }
  };

  const restore = async (n: number) => {
    try {
      const x = await api<Artifact>("POST", `/api/artifacts/${id}/restore`, { n });
      setA(x); setVersion(null); setCode(x.content || ""); setFrameKey((k) => k + 1);
      toast(`Version ${n} rétablie (enregistrée comme version ${x.version}).`);
    } catch (e: any) { toast(e.message, "error"); }
  };

  const runCheck = async () => {
    setChecking(true);
    try { setCheck(await api("POST", `/api/artifacts/${id}/check`, { runtime: true })); } catch (e: any) { toast(e.message, "error"); }
    setChecking(false);
  };

  const rename = async () => {
    const t = window.prompt("Titre de l'artefact", a?.title || "");
    if (!t || !t.trim()) return;
    try { setA({ ...(await api<Artifact>("PATCH", `/api/artifacts/${id}`, { title: t.trim() })), content: a?.content }); } catch (e: any) { toast(e.message, "error"); }
  };

  const full = () => { box.current?.requestFullscreen?.().catch(() => toast("Plein écran refusé par le système.", "error")); };
  if (!a) return <div className="aview"><p className="muted pad">Chargement…</p></div>;
  const latest = a.version;
  const shown = a.shown_version || latest;
  const dirty = code !== (a.content || "");
  return (
    <div className={`aview ${compact ? "compact" : ""}`} ref={box}>
      <header className="aview-head">
        <div className="aview-title">
          <b title={a.title} onDoubleClick={rename}>{a.title}</b>
          <span className="tag ghost">{a.kind_label}</span>
          <select className="select compact" value={shown} aria-label="Version"
            onChange={(e) => { const n = +e.target.value; const v = n === latest ? null : n; setVersion(v); load(v); }}>
            {(a.versions || []).map((v) => <option key={v.n} value={v.n}>v{v.n}{v.n === latest ? " (actuelle)" : ""} — {v.note.slice(0, 40)}</option>)}
          </select>
        </div>
        <div className="seg two" role="tablist" aria-label="Affichage">
          <button className={mode === "apercu" ? "on" : ""} onClick={() => setMode("apercu")}><Icon name="eye" size={14} /> Aperçu</button>
          <button className={mode === "code" ? "on" : ""} onClick={() => setMode("code")}><Icon name="code" size={14} /> Code</button>
        </div>
        <span className="aview-tools">
          <button className={`icon-btn ${picking ? "on" : ""}`} title="Sélectionner un élément de l'aperçu pour le modifier" aria-label="Sélectionner un élément" onClick={pick}><Icon name="cursor" size={16} /></button>
          <button className="icon-btn" title="Recharger l'aperçu" aria-label="Recharger" onClick={() => { setErrors([]); setFrameKey((k) => k + 1); }}><Icon name="refresh" size={16} /></button>
          <button className="icon-btn" title="Contrôler (code et exécution)" aria-label="Contrôler" onClick={runCheck} disabled={checking}><Icon name="shield" size={16} /></button>
          <button className="icon-btn" title="Télécharger en HTML autonome" aria-label="Télécharger" onClick={() => download(`/api/artifacts/${id}/export?format=html${version ? `&v=${version}` : ""}`, `${a.title}.html`).catch((e) => toast(e.message, "error"))}><Icon name="download" size={16} /></button>
          <button className="icon-btn" title="Exporter (archive : page, source et images)" aria-label="Exporter" onClick={() => download(`/api/artifacts/${id}/export?format=zip`, `${a.title}.zip`).catch((e) => toast(e.message, "error"))}><Icon name="upload" size={16} /></button>
          <button className="icon-btn" title="Plein écran" aria-label="Plein écran" onClick={full}><Icon name="expand" size={16} /></button>
          {onClose && <button className="icon-btn" title="Fermer" aria-label="Fermer" onClick={onClose}><Icon name="x" size={16} /></button>}
        </span>
      </header>

      {version && version !== latest && (
        <div className="notice info slim"><Icon name="history" size={15} /><span>Vous regardez la version {version}.</span>
          <button className="btn" onClick={() => restore(version)}>Revenir à cette version</button>
          <button className="link" onClick={() => { setVersion(null); load(null); }}>Version actuelle</button></div>)}
      {picking && <div className="notice info slim"><Icon name="cursor" size={15} /><span>Cliquez sur un élément de l'aperçu.</span><button className="link" onClick={pick}>Annuler</button></div>}

      <div className="aview-body">
        <iframe key={frameKey} ref={frame} title={a.title} className={mode === "apercu" ? "" : "hidden-frame"}
          sandbox="allow-scripts allow-modals allow-downloads allow-pointer-lock" src={`${a.sandbox_url}`}
          referrerPolicy="no-referrer" />
        {mode === "code" && (
          <div className="aview-code">
            <textarea value={code} spellCheck={false} onChange={(e) => setCode(e.target.value)} aria-label="Code de l'artefact" />
            <div className="row">
              <span className="muted small">{code.length.toLocaleString("fr-FR")} caractères · une modification enregistrée crée une nouvelle version</span>
              <span className="grow" />
              <button className="btn" onClick={() => navigator.clipboard.writeText(code).then(() => toast("Code copié."))}><Icon name="copy" size={14} /> Copier</button>
              <button className="btn primary" disabled={!dirty} onClick={saveCode}>Enregistrer la version</button>
            </div>
          </div>
        )}
      </div>

      {(errors.length > 0 || check) && (
        <div className="aview-checks">
          {errors.length > 0 && <div className="notice error slim"><Icon name="warn" size={15} /><span>{errors.length} erreur{errors.length > 1 ? "s" : ""} JavaScript dans l'aperçu : {errors[0]}</span>
            <button className="btn" onClick={() => submitAsk("Corrige ces erreurs JavaScript sans rien changer d'autre :\n- " + errors.slice(0, 6).join("\n- "), null)}>Faire corriger</button></div>}
          {check && <div className={`notice ${check.ok ? "info" : "warn"} slim`}><Icon name="shield" size={15} />
            <span>{check.ok ? "Contrôle réussi" : "Problèmes relevés"} — {check.runtime?.checked ? "exécuté dans un navigateur isolé" : `code seulement (${check.runtime?.note || ""})`}
              {check.issues?.length > 0 && <>: {check.issues.map((i: any) => i.text).join(" · ")}</>}</span>
            <button className="link" onClick={() => setCheck(null)}>Fermer</button></div>}
        </div>
      )}

      <footer className="aview-ask">
        {sel && <div className="sel-chip"><Icon name="cursor" size={13} /> <code>{sel.selector}</code><span className="muted">{sel.text.slice(0, 60)}</span>
          <button className="icon-btn" aria-label="Retirer la sélection" onClick={() => setSel(null)}><Icon name="x" size={13} /></button></div>}
        <div className="row">
          <input className="input" value={ask} placeholder={sel ? "Que faut-il changer sur cet élément ?" : "Modifier : décrivez le changement (ex. « mets le bouton en rouge »)"}
            onChange={(e) => setAsk(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") submitAsk(); }} aria-label="Modification demandée" />
          <button className="btn primary" disabled={!ask.trim()} onClick={() => submitAsk()}><Icon name="sparkle" size={14} /> Modifier</button>
        </div>
      </footer>
    </div>
  );
}
