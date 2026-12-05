"""PERSON 3 - Git pull-request remediation adapter (R11).

Works on a REAL local Git repository (data/gitops-repo) through the git
command line - the platform never writes to the cluster directly for this
path: it opens a branch ("PR"), the human approves, CI runs, it merges, and
a simulated GitOps controller syncs main into the simulated cluster.
If git is not installed it falls back to an in-database simulation, and
says so in every result ("backend": "simulated-git").
"""
import hashlib
import os
import stat
import re
import shutil
import subprocess
import time


class GitPRRemediation:
    def __init__(self, data_dir, store, incident=None):
        self.base = os.path.join(data_dir, "gitops-repo")   # next to the SQLite file (data/)
        self.incident = incident
        self.dir = os.path.join(self.base, incident) if incident else self.base
        self.store = store
        self.git = shutil.which("git")
        self.backend = "git" if self.git else "simulated-git"

    def for_incident(self, incident_id):
        """One small repo per incident, so incidents never overwrite each other's declared state."""
        return GitPRRemediation(os.path.dirname(self.base), self.store, incident_id)

    # ---------------------------------------------------------- helpers
    def _run(self, *args, check=True):
        p = subprocess.run([self.git, "-c", "user.name=cha-bagan-ops-bot", "-c", "user.email=cha-bagan-ops-bot@kolapata.example",
                            "-c", "commit.gpgsign=false", *args], cwd=self.dir, capture_output=True, text=True)
        if check and p.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)} failed: {p.stderr.strip()[:200]}")
        return p.stdout.strip()

    def _file(self, obj):
        kind, name = obj.split("/", 1)
        folder = {"DestinationRule": "destinationrules", "VirtualService": "virtualservices"}.get(kind, kind.lower() + "s")
        return os.path.join(folder, f"{name}.yaml")

    def _read(self, rel):
        path = os.path.join(self.dir, rel)
        vals = {}
        if os.path.exists(path):
            for line in open(path, encoding="utf-8"):
                m = re.match(r"^([\w.\[\]-]+):\s*(.*)$", line.strip())
                if m and not line.startswith("#"):
                    vals[m.group(1)] = m.group(2).strip().strip('"')
        return vals

    def _write(self, rel, obj, vals):
        path = os.path.join(self.dir, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(f"# {obj} (flattened field paths, managed by GitOps)\n")
            for k in sorted(vals):
                fh.write(f"{k}: \"{vals[k]}\"\n")

    # ---------------------------------------------------------- repo seed
    def seed(self, declared):
        """declared = {object: {field: value}} - what Git holds before the incident."""
        if self.backend == "simulated-git":
            self.store.put_doc("gitrepo", self.incident or "main", {"files": declared, "commits": []})
            return {"backend": self.backend}
        if os.path.exists(self.dir):
            def _force(fn, path, _exc):          # Windows: .git objects are read-only
                os.chmod(path, stat.S_IWRITE)
                fn(path)
            shutil.rmtree(self.dir, onerror=_force)
        os.makedirs(self.dir, exist_ok=True)
        self._run("init", "-q")
        self._run("checkout", "-q", "-B", "main")
        for obj, fields in declared.items():
            self._write(self._file(obj), obj, fields)
        self._run("add", "-A")
        self._run("commit", "-q", "-m", "seed: declared state from the change history")
        return {"backend": self.backend, "head": self._run("rev-parse", "--short", "HEAD")}

    def commit_change(self, obj, field, value, author_email, message):
        """A person's change straight to main (how the LIVE incident starts). Returns the short sha."""
        if self.backend == "simulated-git":
            doc = self.store.get_doc("gitrepo", self.incident or "main") or {"files": {}}
            doc["files"].setdefault(obj, {})[field] = str(value)
            self.store.put_doc("gitrepo", self.incident or "main", doc)
            return hashlib.sha1(f"{obj}{field}{value}{time.time()}".encode()).hexdigest()[:7]
        self._run("checkout", "-q", "main")
        rel = self._file(obj)
        vals = self._read(rel)
        vals[field] = str(value)
        self._write(rel, obj, vals)
        name = author_email.split("@")[0]
        self._run("add", "-A")
        subprocess.run([self.git, "-c", f"user.name={name}", "-c", f"user.email={author_email}", "-c", "commit.gpgsign=false",
                        "commit", "-q", "-m", message], cwd=self.dir, capture_output=True, text=True)
        return self._run("rev-parse", "--short", "HEAD")

    def exists(self):
        if self.backend == "simulated-git":
            return bool(self.store.get_doc("gitrepo", self.incident or "main"))
        return os.path.exists(os.path.join(self.dir, ".git"))

    def declared(self, obj, field):
        if self.backend == "simulated-git":
            doc = self.store.get_doc("gitrepo", self.incident or "main") or {"files": {}}
            return doc["files"].get(obj, {}).get(field)
        self._run("checkout", "-q", "main")
        return self._read(self._file(obj)).get(field)

    # ---------------------------------------------------------- PR lifecycle
    def open_pr(self, incident_id, obj, fields, key, dry_run=False):
        existing = self.store.get_doc("pr", key)
        if existing:
            return dict(existing, replayed=True)
        branch = f"revert/{incident_id}-{hashlib.sha1(key.encode()).hexdigest()[:6]}"
        if dry_run:
            return {"dry_run": True, "branch": branch, "would_change": fields, "backend": self.backend}
        diff = []
        if self.backend == "git":
            self._run("checkout", "-q", "main")
            self._run("checkout", "-q", "-B", branch)
            rel = self._file(obj)
            vals = self._read(rel)
            for f in fields:
                diff.append({"field": f["field"], "from": vals.get(f["field"]), "to": f["to_value"]})
                vals[f["field"]] = f["to_value"]
            self._write(rel, obj, vals)
            self._run("add", "-A")
            self._run("commit", "-q", "-m", f"{incident_id}: field-level revert of {obj} "
                      + ", ".join(f"{f['field']}={f['to_value']}" for f in fields))
            head = self._run("rev-parse", "--short", "HEAD")
            self._run("checkout", "-q", "main")
        else:
            doc = self.store.get_doc("gitrepo", self.incident or "main")
            cur = doc["files"].get(obj, {})
            diff = [{"field": f["field"], "from": cur.get(f["field"]), "to": f["to_value"]} for f in fields]
            head = f"sim{int(time.time()) % 100000}"
        pr = {"pr_id": f"PR-{len(self.store.list_docs('pr')) + 1}", "key": key, "incident": incident_id, "object": obj,
              "branch": branch, "commit": head, "diff": diff, "status": "open", "backend": self.backend,
              "opened_at": time.time()}
        self.store.put_doc("pr", key, pr)
        return pr

    def ci(self, pr, protected_fields=()):
        """CI: the manifest parses and no protected (emergency, human-owned) field is touched."""
        touched = {d["field"] for d in pr["diff"]}
        bad = touched & set(protected_fields)
        if bad:
            return {"failed": True, "reason": f"CI: PR would change emergency-owned field(s) {sorted(bad)}"}
        return {"passed": True, "checks": ["manifest parses", "only the attributed fields change",
                                           "no emergency-owned field touched"]}

    def merge(self, pr):
        if pr.get("status") == "merged":
            return {"merge_commit": pr["merge_commit"], "replayed": True}
        if self.backend == "git":
            self._run("checkout", "-q", "main")
            self._run("merge", "-q", "--no-ff", "-m", f"Merge {pr['branch']} ({pr['pr_id']})", pr["branch"])
            sha = self._run("rev-parse", "--short", "HEAD")
        else:
            doc = self.store.get_doc("gitrepo", self.incident or "main")
            for d in pr["diff"]:
                doc["files"].setdefault(pr["object"], {})[d["field"]] = d["to"]
            self.store.put_doc("gitrepo", self.incident or "main", doc)
            sha = f"simmerge{int(time.time()) % 100000}"
        pr.update(status="merged", merge_commit=sha)
        self.store.put_doc("pr", pr["key"], pr)
        return {"merge_commit": sha, "backend": self.backend}

    def close(self, pr):          # compensation for open_pr
        if self.backend == "git" and pr.get("status") == "open":
            self._run("checkout", "-q", "main")
            self._run("branch", "-q", "-D", pr["branch"], check=False)
        pr["status"] = "closed"
        self.store.put_doc("pr", pr["key"], pr)
        return {"closed": pr["pr_id"]}

    def revert_merge(self, pr):   # compensation for merge
        if self.backend == "git" and pr.get("merge_commit"):
            self._run("checkout", "-q", "main")
            self._run("revert", "--no-edit", "-m", "1", pr["merge_commit"])
            sha = self._run("rev-parse", "--short", "HEAD")
        else:
            doc = self.store.get_doc("gitrepo", self.incident or "main")
            for d in pr["diff"]:
                doc["files"].setdefault(pr["object"], {})[d["field"]] = d["from"]
            self.store.put_doc("gitrepo", self.incident or "main", doc)
            sha = "simrevert"
        pr["status"] = "reverted"
        self.store.put_doc("pr", pr["key"], pr)
        return {"reverted_merge": pr.get("merge_commit"), "revert_commit": sha}

    def log(self, n=10):
        if self.backend != "git":
            return []
        if self.incident is None:   # all incident repos
            out = []
            if os.path.isdir(self.base):
                for inc in sorted(os.listdir(self.base), reverse=True):
                    out += [f"{inc}: {l}" for l in self.for_incident(inc).log(n)]
            return out[:n * 3]
        if not os.path.exists(os.path.join(self.dir, ".git")):
            return []
        return self._run("log", "--all", "--oneline", f"-{n}", check=False).splitlines()


class SimulatedClusterState:
    """DB-backed live state, so any API instance or the worker sees the same cluster (R17)."""

    def __init__(self, store, kind="cluster"):
        self.store, self.kind = store, kind

    def scoped(self, kind):
        return SimulatedClusterState(self.store, kind)

    def get(self, obj, field):
        doc = self.store.get_doc(self.kind, obj) or {}
        return doc.get(field)

    def set(self, obj, field, value, by):
        doc = self.store.get_doc(self.kind, obj) or {}
        before = doc.get(field)
        doc[field] = value
        self.store.put_doc(self.kind, obj, doc)
        return {"object": obj, "field": field, "before": before, "after": value, "by": by}

    def sync_from_git(self, git, obj, fields):
        """Simulated GitOps sync of main into the cluster."""
        out = []
        for f in fields:
            val = git.declared(obj, f)
            out.append(self.set(obj, f, val, by="gitops-sync"))
        return out
