"""Sauvegardes automatiques et restauration (archives .zip dans le dossier backups/).

0.9.0 : plus de base de connaissances. Un éventuel knowledge.db d'une ancienne version
reste sur le disque, intact et inaccessible : il est copié tel quel dans l'archive s'il
existe, mais la restauration ne le touche jamais (ni effacé, ni remplacé)."""
import json
import os
import re
import shutil
import time
import zipfile
from pathlib import Path

from .config import DEFAULTS, OBSOLETE_SETTINGS, _merge

NAME_RE = re.compile(r"^jarvis-\d{8}-\d{6}(-[a-z]+)?\.zip$")


class Backups:
    def __init__(self, home: Path, store, settings, keys):
        self.home, self.store, self.settings, self.keys = home, store, settings, keys
        self.dir = home / "backups"
        self.dir.mkdir(parents=True, exist_ok=True)

    def list(self):
        out = []
        for p in sorted(self.dir.glob("jarvis-*.zip"), reverse=True):
            if NAME_RE.match(p.name):
                out.append({"name": p.name, "bytes": p.stat().st_size, "created": p.stat().st_mtime})
        return out

    def create(self, tag="manuel"):
        name = f"jarvis-{time.strftime('%Y%m%d-%H%M%S')}-{tag}.zip"
        tmp_db = self.dir / "_snapshot.db"
        try:
            self.store.snapshot(tmp_db)
            with zipfile.ZipFile(self.dir / name, "w", zipfile.ZIP_DEFLATED) as z:
                z.write(tmp_db, "jarvis.db")
                for legacy in ("knowledge.db", "knowledge.db-wal", "knowledge.db-shm"):
                    if (self.home / legacy).is_file():   # ancienne base, copiée telle quelle, jamais ouverte
                        z.write(self.home / legacy, legacy)
                for f in ("settings.json", "keys.json"):
                    if (self.home / f).exists():
                        z.write(self.home / f, f)
                self._excluded = []
                self._add_files(z)
                self._add_milo_projects(z)
                if self._excluded:
                    z.writestr("SAUVEGARDE-INCOMPLETE.txt",
                               "Fichiers non inclus dans cette sauvegarde :\n"
                               + "\n".join(self._excluded))
        finally:
            tmp_db.unlink(missing_ok=True)
        self._prune()
        return name

    def _add_files(self, z, limit=300 * 1024 * 1024):
        """Créations de l'espace de travail : images et fichiers gardés (enregistrés ou utilisés par un artefact).
        Les images temporaires non enregistrées ne sont pas sauvegardées. Au plus `limit` octets."""
        files = self.home / "files"
        if not files.is_dir():
            return
        try:
            with self.store.lock:
                rows = self.store.db.execute(
                    "SELECT id, path, saved FROM resources WHERE deleted IS NULL AND path IS NOT NULL").fetchall()
                used = set()
                for r in self.store.db.execute("SELECT content FROM artifact_versions"):
                    used.update(int(x) for x in re.findall(r"jarvis-image:(\d+)", r[0]))
        except Exception:
            return   # base antérieure à la 0.7 : rien à ajouter
        total = 0
        for rid, rel, saved in rows:
            if not saved and rid not in used:
                continue
            p = (files / rel).resolve()
            if files.resolve() not in p.parents or not p.is_file():
                continue
            total += p.stat().st_size
            if total > limit:
                self._excluded.append(f"files/{rel} (plafond de sauvegarde atteint)")
                continue
            try:
                z.write(p, "files/" + rel)
            except OSError as e:
                self._excluded.append(f"files/{rel} (illisible : {e})")

    def _add_milo_projects(self, z, limit=300 * 1024 * 1024):
        """Projets Milo : résultats, imports, journal et agents (home/milo_projects).

        Sans eux, une restauration perdait tout le travail des projets. Les
        liens symboliques sont ignorés et la taille totale est plafonnée."""
        root = self.home / "milo_projects"
        if not root.is_dir():
            return
        total = 0
        for f in sorted(root.rglob("*")):
            if f.is_symlink() or not f.is_file():
                continue
            total += f.stat().st_size
            if total > limit:
                self._excluded.append(
                    f"milo_projects/{f.relative_to(root).as_posix()} (plafond atteint)")
                continue
            try:
                z.write(f, "milo_projects/" + f.relative_to(root).as_posix())
            except OSError as e:
                self._excluded.append(
                    f"milo_projects/{f.relative_to(root).as_posix()} (illisible : {e})")

    def _prune(self):
        keep = max(1, int(self.settings.get("backup_keep", 7)))
        autos = [b for b in self.list() if b["name"].endswith("-auto.zip")]
        for b in autos[keep:]:
            (self.dir / b["name"]).unlink(missing_ok=True)

    def auto(self):
        """Une sauvegarde automatique par jour au plus."""
        autos = [b for b in self.list() if b["name"].endswith("-auto.zip")]
        if autos and time.time() - autos[0]["created"] < 20 * 3600:
            return None
        if self.store.stats()["messages"] == 0 and self.store.stats()["memories"] == 0:
            return None
        return self.create("auto")

    def restore(self, name):
        if not NAME_RE.match(name) or not (self.dir / name).exists():
            raise ValueError("Sauvegarde introuvable")
        with zipfile.ZipFile(self.dir / name) as z:
            if "jarvis.db" not in z.namelist():
                raise ValueError("Archive invalide : base de données absente")
            safety = self.create("avantrestauration")
            self.store.close()
            # knowledge.db éventuel : jamais touché par la restauration (voir en-tête du module)
            try:
                for suffix in ("-wal", "-shm"):
                    Path(str(self.store.path) + suffix).unlink(missing_ok=True)
                tmp = self.store.path.with_suffix(".restore")
                tmp.write_bytes(z.read("jarvis.db"))
                os.replace(tmp, self.store.path)
                if "keys.json" in z.namelist():
                    (self.home / "keys.json").write_bytes(z.read("keys.json"))
                files = (self.home / "files").resolve()
                for n in z.namelist():   # créations de l'espace de travail (chemins contrôlés)
                    if n.startswith("files/") and not n.endswith("/"):
                        dest = (self.home / n).resolve()
                        if files in dest.parents and ".." not in n:
                            dest.parent.mkdir(parents=True, exist_ok=True)
                            dest.write_bytes(z.read(n))
                milo_names = [n for n in z.namelist()
                              if n.startswith("milo_projects/") and not n.endswith("/")]
                if milo_names:   # anciennes sauvegardes sans projets : on ne touche à rien
                    root = (self.home / "milo_projects").resolve()
                    staging = self.home / "_milo_projects_restore"
                    shutil.rmtree(staging, ignore_errors=True)
                    try:
                        for n in milo_names:
                            dest = (staging / n[len("milo_projects/"):]).resolve()
                            if staging.resolve() in dest.parents and ".." not in n:
                                dest.parent.mkdir(parents=True, exist_ok=True)
                                dest.write_bytes(z.read(n))
                        shutil.rmtree(root, ignore_errors=True)
                        os.replace(staging, root)
                    finally:
                        shutil.rmtree(staging, ignore_errors=True)
                if "settings.json" in z.namelist():
                    self.settings.data = _merge(DEFAULTS, json.loads(z.read("settings.json").decode("utf-8")))
                    for obsolete in OBSOLETE_SETTINGS:
                        self.settings.data.pop(obsolete, None)
                    self.settings.save()
            finally:
                self.store.reopen()
                self.keys.reload()
        return {"restored": name, "safety_backup": safety}
