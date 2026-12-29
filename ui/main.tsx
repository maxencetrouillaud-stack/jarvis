import React, { useCallback, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { api, AppState, Conversation } from "./api";
import { ChatView } from "./chat";
import { Icon, Orb, Phase, useToasts } from "./common";
import { MemoryView, ModelsView, SettingsView, Setup } from "./panels";
import { UpdateBanner } from "./update";
import { BrowserView } from "./browser";
import { MiloView } from "./milo";

/**
 * Interface 0.9.0 — structure familière type Claude (sans reprendre son identité) :
 * colonne de gauche (Nouveau chat, chats, Projets, accès simples, Paramètres en bas),
 * conversation au centre, artefact/résultat à droite (géré dans chat.tsx / milo.tsx).
 * Vues restantes : chat, milo (projet), browser, memory (liste), models, settings.
 */
type View = "chat" | "milo" | "browser" | "memory" | "models" | "settings";

interface MiloProject { id: string; idea: string; title?: string; status?: string; updated?: number }

/**
 * Ouverture d'un projet depuis la colonne de gauche : onOpenProject(id) affiche la vue
 * "milo" et passe l'id à MiloView via le prop openProjectId={{ id, n }} (n = horodatage,
 * pour rouvrir le même projet deux fois de suite). En secours, l'événement
 * "milo:open-project" {detail:{id}} est aussi émis et l'id est gardé dans
 * sessionStorage ("milo-open-project"). « Nouveau projet » émet "milo:new-project".
 */
const OPEN_PROJECT_EVENT = "milo:open-project";
const OPEN_PROJECT_KEY = "milo-open-project";

/** Recherche globale Ctrl+K : mémoire personnelle et conversations (plus de connaissances). */
function GlobalSearch({ onConv, onMemory }: { onConv: (id: string) => void; onMemory: () => void }) {
  const [q, setQ] = useState("");
  const [res, setRes] = useState<any | null>(null);
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (q.trim().length < 2) { setRes(null); return; }
    const t = setTimeout(() => api("GET", `/api/global-search?q=${encodeURIComponent(q)}`).then((r) => { setRes(r); setOpen(true); }).catch(() => setRes(null)), 220);
    return () => clearTimeout(t);
  }, [q]);
  useEffect(() => {
    const out = (e: MouseEvent) => { if (!box.current?.contains(e.target as Node)) setOpen(false); };
    const key = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); box.current?.querySelector("input")?.focus(); }
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", out); document.addEventListener("keydown", key);
    return () => { document.removeEventListener("mousedown", out); document.removeEventListener("keydown", key); };
  }, []);
  const pick = (fn: () => void) => { setOpen(false); setQ(""); fn(); };
  // Le backend 0.9.0 ne renvoie plus de champ "knowledge" ; on tolère son absence (et celle des autres).
  const memories: any[] = res?.memories || [];
  const messages: any[] = res?.messages || [];
  const empty = res && !memories.length && !messages.length;
  return (
    <div className="gsearch" ref={box}>
      <div className="field-icon"><Icon name="search" size={15} />
        <input value={q} placeholder="Rechercher  (Ctrl+K)" aria-label="Recherche globale : mémoire et conversations"
          onChange={(e) => setQ(e.target.value)} onFocus={() => res && setOpen(true)} /></div>
      {open && res && (
        <div className="gresults">
          {empty && <p className="muted pad">Aucun résultat.</p>}
          {memories.length > 0 && <h4>Mémoire personnelle</h4>}
          {memories.map((r: any) => <button key={`m${r.id}`} onClick={() => pick(onMemory)}><b>{r.category}</b><span>{String(r.content || "").slice(0, 150)}</span></button>)}
          {messages.length > 0 && <h4>Conversations</h4>}
          {messages.map((r: any) => <button key={`c${r.id}`} onClick={() => pick(() => onConv(r.conv_id))}><b>{r.title}</b><span>{String(r.content || "").slice(0, 150)}</span></button>)}
        </div>
      )}
    </div>
  );
}

function App() {
  const [state, setState] = useState<AppState | null>(null);
  const [fatal, setFatal] = useState("");
  const [view, setView] = useState<View>("chat");
  const [phase, setPhase] = useState<Phase>("idle");
  const [setup, setSetup] = useState(false);
  const [jump, setJump] = useState<{ id: string; n: number } | null>(null);
  const [newChat, setNewChat] = useState<{ n: number } | null>(null);
  const [ask, setAsk] = useState<{ text: string; n: number; tool?: string; tab_id?: string } | null>(null);
  const [openUrl, setOpenUrl] = useState<{ url: string; n: number } | null>(null);
  const [browserSide, setBrowserSide] = useState<{ side: "pagesia" | ""; n: number } | null>(null);
  const [convs, setConvs] = useState<Conversation[]>([]);
  const [currentConv, setCurrentConv] = useState<string | null>(null);
  const [projects, setProjects] = useState<MiloProject[]>([]);
  const [openProject, setOpenProject] = useState<{ id: string; n: number } | null>(null);
  const [sidebarOpen, setSidebarOpen] = useState(() => typeof window === "undefined" || window.innerWidth > 900);
  const { push, view: toasts } = useToasts();

  const refreshState = useCallback(() => { api<AppState>("GET", "/api/state").then(setState).catch(() => {}); }, []);
  const loadConvs = useCallback(() => { api<Conversation[]>("GET", "/api/conversations").then(setConvs).catch(() => {}); }, []);
  const loadProjects = useCallback(() => { api<MiloProject[]>("GET", "/api/milo/projects").then((ps) => setProjects(Array.isArray(ps) ? ps : [])).catch(() => {}); }, []);

  useEffect(() => {
    (async () => {
      try {
        const st = await api<AppState>("GET", "/api/state");
        setState(st);
        setSetup(st.first_run);
        setState(await api<AppState>("POST", "/api/models/refresh", {}));
      } catch (e: any) { setFatal(e.message); }
    })();
    loadConvs();
    loadProjects();
  }, [loadConvs, loadProjects]);

  // Les listes de gauche restent à jour quand on revient d'une autre vue,
  // et les projets se rafraîchissent doucement (statuts pendant un run).
  useEffect(() => { loadConvs(); loadProjects(); }, [view, loadConvs, loadProjects]);
  useEffect(() => {
    const t = setInterval(loadProjects, 20000);
    return () => clearInterval(t);
  }, [loadProjects]);

  useEffect(() => {   // signe de vie : en mode application, Milo s'arrête quand sa fenêtre est fermée
    const t = setInterval(() => { api("POST", "/api/heartbeat", {}).catch(() => {}); }, 20000);
    return () => clearInterval(t);
  }, []);

  useEffect(() => { if (state) document.title = state.settings.assistant_name || "Milo"; }, [state?.settings.assistant_name]);

  if (fatal) return <div className="boot"><p>Impossible de joindre le moteur de Milo : {fatal}</p><button className="btn primary" onClick={() => location.reload()}>Réessayer</button></div>;
  if (!state) return <div className="boot"><Orb phase="thinking" size={110} /></div>;

  const closeSidebarOnSmall = () => { if (window.innerWidth <= 900) setSidebarOpen(false); };
  const go = (v: View) => { setView(v); closeSidebarOnSmall(); };
  const startNewChat = () => { setNewChat({ n: Date.now() }); go("chat"); };   // ChatView confirme via onCurrentChange
  const openConv = (id: string) => { setJump({ id, n: Date.now() }); go("chat"); };
  const askJarvis = (text: string, tool?: string, tab_id?: string) => { setAsk({ text, n: Date.now(), tool, tab_id }); setView("chat"); };
  const goUrl = (url: string) => { setOpenUrl({ url, n: Date.now() }); setView("browser"); };
  const openAiPages = () => { setBrowserSide({ side: "pagesia", n: Date.now() }); go("browser"); };

  /** Callback d'ouverture de projet : voir le branchement documenté en haut du fichier. */
  const onOpenProject = (id: string) => {
    setOpenProject({ id, n: Date.now() });
    try { sessionStorage.setItem(OPEN_PROJECT_KEY, id); } catch { /* stockage indisponible : l'événement suffit */ }
    window.dispatchEvent(new CustomEvent(OPEN_PROJECT_EVENT, { detail: { id } }));
    go("milo");
  };
  const newProject = () => {
    try { sessionStorage.removeItem(OPEN_PROJECT_KEY); } catch { /* idem */ }
    window.dispatchEvent(new CustomEvent("milo:new-project"));
    go("milo");
  };

  const renameConv = async (c: Conversation) => {
    const title = window.prompt("Nouveau titre de la conversation", c.title);
    if (title && title.trim()) {
      await api("PATCH", `/api/conversations/${c.id}`, { title: title.trim() }).catch((e) => push(e.message, "error"));
      loadConvs();
    }
  };
  const removeConv = async (c: Conversation) => {
    if (!window.confirm(`Supprimer définitivement la conversation « ${c.title} » ?`)) return;
    await api("DELETE", `/api/conversations/${c.id}`).catch((e) => push(e.message, "error"));
    if (currentConv === c.id) startNewChat();
    loadConvs();
    refreshState();
  };

  const common = { state, setState, toast: push, refreshState };
  const name = state.settings.assistant_name || "Milo";
  const navBtn = (v: View, icon: string, label: string, onClick?: () => void) => (
    <button className={`side-nav ${view === v && !onClick ? "on" : ""}`} onClick={onClick || (() => go(v))}
      aria-current={view === v && !onClick ? "page" : undefined}>
      <Icon name={icon} size={17} /><span>{label}</span>
    </button>
  );

  return (
    <div className={`shell ${sidebarOpen ? "" : "sidebar-closed"}`}>
      {!sidebarOpen && (
        <button className="sidebar-toggle" onClick={() => setSidebarOpen(true)} title="Afficher la colonne de gauche" aria-label="Afficher la colonne de gauche">
          <Icon name="panel" size={18} />
        </button>
      )}
      {sidebarOpen && <div className="sidebar-backdrop" onClick={() => setSidebarOpen(false)} aria-hidden="true" />}
      <nav className={`sidebar ${sidebarOpen ? "open" : "closed"}`} aria-label="Navigation" aria-hidden={!sidebarOpen}>
        <div className="side-brand">
          <Orb phase={phase} size={34} />
          <span className="side-brand-name">{name}</span>
          <span className="grow" />
          <button className="icon-btn" onClick={() => setSidebarOpen(false)} title="Masquer la colonne" aria-label="Masquer la colonne">
            <Icon name="panel" size={16} />
          </button>
        </div>

        <button className="btn primary wide side-new" onClick={startNewChat}><Icon name="plus" /> Nouveau chat</button>
        <GlobalSearch onMemory={() => go("memory")} onConv={openConv} />

        <div className="side-section side-chats">
          <h4>Chats</h4>
          <div className="side-list">
            {convs.length === 0 ? <p className="muted pad">Vos conversations apparaîtront ici.</p> : convs.map((c) => (
              <div key={c.id} className={`conv ${view === "chat" && c.id === currentConv ? "on" : ""}`}>
                <button className="conv-main" onClick={() => openConv(c.id)} title={c.title}>
                  <span className="conv-title">{c.title}</span>
                </button>
                <span className="conv-actions">
                  <button className="icon-btn" title="Renommer" aria-label="Renommer" onClick={() => renameConv(c)}><Icon name="edit" size={14} /></button>
                  <button className="icon-btn" title="Supprimer" aria-label="Supprimer" onClick={() => removeConv(c)}><Icon name="trash" size={14} /></button>
                </span>
              </div>
            ))}
          </div>
        </div>

        <div className="side-section side-projects">
          <div className="side-section-head">
            <h4>Projets</h4>
            <button className="icon-btn" onClick={newProject} title="Nouveau projet" aria-label="Nouveau projet"><Icon name="plus" size={15} /></button>
          </div>
          <div className="side-list">
            {projects.length === 0 ? <p className="muted pad">Aucun projet pour l'instant. Le + en crée un, avec son chat.</p> : projects.map((p) => (
              <button key={p.id} className={`side-project ${view === "milo" && openProject?.id === p.id ? "on" : ""}`}
                onClick={() => onOpenProject(p.id)} title={p.title || p.idea}>
                <Icon name="folder" size={15} />
                <span className="side-project-title">{p.title || p.idea}</span>
                {p.status && <span className="side-project-status">{p.status}</span>}
              </button>
            ))}
          </div>
        </div>

        <div className="side-access">
          {navBtn("browser", "globe", "Navigateur")}
          <button className="side-nav" onClick={openAiPages}><Icon name="sparkle" size={17} /><span>Pages IA</span></button>
          {navBtn("memory", "memory", "Mémoire")}
          {navBtn("models", "models", "Modèles")}
        </div>
        <div className="side-foot">
          {navBtn("settings", "settings", "Paramètres")}
          <span className="ver">v{state.version}</span>
        </div>
      </nav>

      <main className="stage">
        <UpdateBanner state={state} toast={push} />
        <div hidden={view !== "chat"} className="view">
          <ChatView {...common} active={view === "chat"} phase={phase} setPhase={setPhase}
            goModels={() => go("models")} jump={jump} newChat={newChat} ask={ask} openUrl={goUrl}
            title={convs.find((c) => c.id === currentConv)?.title}
            onCurrentChange={setCurrentConv} onConvsChanged={loadConvs}
            go={(v) => go(v as View)} />
        </div>
        {view === "browser" && <div className="view"><BrowserView toast={push} active openUrl={openUrl} openSide={browserSide}
          goSettings={() => go("settings")} askJarvis={(t, tab) => askJarvis(t, "page", tab)} /></div>}
        {view === "milo" && <div className="view scroll"><MiloView toast={push} active openUrl={goUrl} openProjectId={openProject} /></div>}
        {view === "memory" && <div className="view scroll"><MemoryView {...common} active /></div>}
        {view === "models" && <div className="view scroll"><ModelsView {...common} active /></div>}
        {view === "settings" && <div className="view scroll"><SettingsView {...common} active /></div>}
      </main>
      {setup && <Setup state={state} setState={setState} toast={push} onDone={() => setSetup(false)} />}
      {toasts}
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<App />);
