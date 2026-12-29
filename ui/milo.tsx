import React, { useEffect, useState } from "react";
import { api, fmtDate } from "./api";
import { Icon } from "./common";

type Toast = (t: string, k?: string) => void;

const TYPE_LABELS: Record<string, string> = {
  architecture: "Architecture", code: "Code", design: "Graphismes", image: "Images",
  longdoc: "Longs documents", review: "Revue", writing: "Rédaction",
  research: "Recherche", general: "Général",
};
const PROVIDER_LABELS: Record<string, string> = {
  anthropic: "Claude", openai: "GPT", gemini: "Gemini", qwen: "Qwen", ollama: "Local (Ollama)",
};

/** Projet Milo : Milo découpe l'idée en local (sans token), répartit les tâches
 *  entre les IA, choisit le niveau de modèle selon la difficulté et tient le budget. */
export function MiloView({ toast, active }: { toast: Toast; active: boolean }) {
  const [idea, setIdea] = useState("");
  const [plan, setPlan] = useState<any>(null);
  const [projects, setProjects] = useState<any[]>([]);
  const [cur, setCur] = useState<any>(null);
  const [busy, setBusy] = useState(false);

  const loadList = () => api<any[]>("GET", "/api/milo/projects").then(setProjects).catch(() => {});
  const loadCur = (id: string) => api<any>("GET", `/api/milo/projects/${id}`).then(setCur).catch(() => {});
  useEffect(() => { if (active) loadList(); }, [active]);
  useEffect(() => {
    if (!cur || !["en cours", "planifié"].includes(cur.status)) return;
    const t = setInterval(() => { loadCur(cur.id); loadList(); }, 3000);
    return () => clearInterval(t);
  }, [cur?.id, cur?.status]);

  const makePlan = async () => {
    setBusy(true);
    try { setPlan(await api("POST", "/api/milo/plan", { idea })); }
    catch (e: any) { toast(e.message, "error"); }
    setBusy(false);
  };
  const launch = async (approve = false) => {
    setBusy(true);
    try {
      const p = await api<any>("POST", "/api/milo/projects", { idea, approve_expensive: approve });
      setPlan(null); setCur(p); loadList();
      toast("Projet lancé : Milo répartit le travail entre les IA.");
    } catch (e: any) { toast(e.message, "error"); }
    setBusy(false);
  };
  const resume = async (approve?: boolean) => {
    try {
      await api("POST", `/api/milo/projects/${cur.id}/run`, { approve_expensive: approve });
      loadCur(cur.id);
    } catch (e: any) { toast(e.message, "error"); }
  };

  const giveFeedback = async (t: any, rating: string) => {
    try { setCur(await api("POST", `/api/milo/projects/${cur.id}/feedback`, { task_id: t.id, rating }));
      toast(rating === "bien" ? "Noté, merci : Milo s'en souviendra." : "Noté : Milo évitera ce modèle pour ce type de tâche si ça se répète."); }
    catch (e: any) { toast(e.message, "error"); }
  };
  const taskRow = (t: any) => (
    <div key={t.id} className="bitem">
      <b>{t.title}</b>
      <i>{TYPE_LABELS[t.type] || t.type} · {t.difficulty} · niveau {t.tier} ·{" "}
        {t.provider ? `${PROVIDER_LABELS[t.provider] || t.provider} (${t.model})` : "aucune IA disponible"} ·{" "}
        estimé {Number(t.estimate_usd || 0).toFixed(4)} $</i>
      {t.status && <small className="muted">État : {t.status}{t.error ? ` — ${t.error}` : ""}</small>}
      {t.result && <details><summary>Résultat</summary><pre className="wrap">{t.result}</pre></details>}
      {cur && t.result && <span className="row small">
        <span className="muted">C'était bien ?</span>
        <button className="link" onClick={() => giveFeedback(t, "bien")}>Bien{t.feedback === "bien" ? " ✓" : ""}</button>
        <button className="link" onClick={() => giveFeedback(t, "pas bien")}>Pas bien{t.feedback === "pas bien" ? " ✓" : ""}</button>
      </span>}
    </div>
  );

  return (
    <div className="panel">
      <header className="panel-head"><div>
        <h2>Projet Milo</h2>
        <p className="muted">Donnez une idée : Milo la découpe sur ce PC, sans consommer de token,
          répartit les tâches entre les IA (code → Qwen, graphismes → GPT, images → Gemini,
          architecture et revue → Claude) et choisit le modèle le moins coûteux capable de réussir.</p>
      </div></header>
      <div className="card">
        <label>Idée de projet
          <textarea className="input" rows={3} value={idea} onChange={(e) => setIdea(e.target.value)}
            placeholder="Ex. « crée une application de suivi de chantier avec une belle interface et un logo »" />
        </label>
        <div className="row">
          <button className="btn" disabled={busy || idea.trim().length < 4} onClick={makePlan}>
            <Icon name="sparkle" size={14} /> Voir le plan et l'estimation</button>
          <button className="btn primary" disabled={busy || idea.trim().length < 4} onClick={() => launch(false)}>
            <Icon name="sparkle" size={14} /> Lancer le projet</button>
        </div>
        {plan && <>
          <p className="muted small">Plan calculé par : {plan.planner}. Estimation totale :{" "}
            <b>{Number(plan.estimate_usd).toFixed(4)} $</b> (plafond projet : {plan.budget_usd} $).</p>
          {plan.learning_notes?.length > 0 && <p className="muted small">Appris de l'historique : {plan.learning_notes.join(" ")}</p>}
          <div className="plist">{plan.tasks.map(taskRow)}</div>
        </>}
      </div>
      {cur && <div className="card">
        <h3>{cur.idea}</h3>
        <p className="muted small">État : {cur.status} · estimé {Number(cur.estimate_usd).toFixed(4)} $ ·
          dépensé {Number(cur.spent_usd || 0).toFixed(4)} $ · créé le {fmtDate(cur.created)}</p>
        <div className="plist">{cur.tasks.map(taskRow)}</div>
        <div className="row">
          {cur.status === "en attente de validation" &&
            <button className="btn primary" onClick={() => resume(true)}>Valider l'étape coûteuse et continuer</button>}
          {["partiel", "en pause", "arrêté (budget)"].includes(cur.status) &&
            <button className="btn" onClick={() => resume()}>Reprendre</button>}
        </div>
      </div>}
      <div className="card">
        <h3>Projets récents</h3>
        {projects.length === 0 && <p className="muted small">Aucun projet Milo pour le moment.</p>}
        <div className="plist">{projects.map((p) => (
          <button key={p.id} className="bitem" onClick={() => loadCur(p.id)}>
            <b>{p.idea}</b><i>{p.status} · {fmtDate(p.updated)} · dépensé {Number(p.spent_usd || 0).toFixed(4)} $</i>
          </button>))}</div>
      </div>
    </div>
  );
}
