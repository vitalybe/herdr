#!/usr/bin/env python3
"""Bridge omnigent sessions into herdr (status, session -> space).

Polls the local omnigent API and, for every herdr pane that is attached to an
omnigent session, reports the session's state to herdr (`pane report-agent`,
source `omnigent-bridge`, agent `omnigent`) and keeps the pane in the herdr
space named after the session's omnigent project or workspace folder.

Usage (run anywhere herdr's CLI can reach the server):

    python3 scripts/omnigent_bridge.py [--api URL] [--interval SECS]
        [--default-space NAME] [--no-move] [--no-open] [--herdr PATH] [--once]
        [--recheck SECS] [--sessions-ttl SECS]

Env: OMNIGENT_API (default http://127.0.0.1:6767), OMNIGENT_BRIDGE_DEFAULT_SPACE
(default `omnigent`), HERDR_SOCKET_PATH is honoured by the herdr CLI.

How it works
- A pane maps to a session when its foreground argv is `omnigent attach <id>`
  or `tmux -S <sock> attach` (control-mode `-C` clients are ignored) and
  <sock> is the tmux_socket of one of the session's terminal resources
  (resolved in parallel and cached per session). process-info runs, in
  parallel, for a pane as soon as `pane list` shows it changed (a shell
  running a command retitles the pane), and otherwise as a fallback every
  --recheck secs for unmapped panes and every 2s for mapped ones (to notice
  the attach process leaving). The session list is
  cached for --sessions-ttl secs; a new `omnigent attach <id>` pane fetches
  just that session, and claims the pane with the session's state at once (an
  idle claim when the omnigent API does not answer), refining later.
- State: pending_elicitations_count > 0 -> blocked, running -> working,
  idle -> idle. Reports only on change plus a 30s heartbeat.
- The bridge releases its claim when the session ends or is archived, or when
  the attach process leaves the pane.
- Surfacing sessions started elsewhere. A session no herdr pane is attached to
  gets a new background tab (`tab create --no-focus`, in the session's existing
  space when there is one) running `omnigent attach <id>`, which the flow above
  then claims, moves and names. Only live top-level sessions qualify: not
  archived, no parent session, not failed, and either running/waiting/blocked
  or with an online runner (an idle session whose runner is offline is dormant
  and attach would fail). A session must stay unattached for OPEN_GRACE_SECS
  first (so a pane about to run attach, or a restored pane list, never gets a
  duplicate), at most OPEN_PER_TICK open per poll, and nothing opens while a
  pane scan failed or the pane/session list is unavailable. Each session is
  opened at most once per bridge run, and never again once any pane has been
  attached to it, so a closed pane (which archives the session) or a detached
  attach is not reopened; a session still live when the bridge restarts and
  without a pane is opened again. --no-open disables this.
- Lifecycle sync. Closing a tracked pane (or its tab) in herdr archives the
  session in omnigent (PATCH /v1/sessions/<id> {"archived": true}); archiving
  a session that was live while tracked closes its pane (and the tab, when it
  was the tab's only pane). A pane counts as closed only after it is missing
  from two consecutive polls of a non-empty pane list, and only when the
  session is still unarchived; a failed or empty list never archives. Neither
  direction triggers the other: the bridge forgets a pane before closing it,
  and an already archived session is never archived again. A pane whose attach
  process exits on its own and closes the pane within one poll looks like a
  user close and archives the session.
- Session -> space: the space label is the omnigent project name
  (/v1/projects) when the session has a known project, else the folder of the
  session's `workspace` path (the main repository's folder when the path is
  inside a git worktree, so linked worktrees join their repo's space), else
  --default-space when no workspace is known. The git lookup runs once per
  path; a path git cannot read uses its own folder name. The pane's whole tab
  moves (`tab space`, keeping the tab and its other panes) when the pane is
  first seen or its label changed, into the existing space (case-insensitive
  label match) or a new space. --no-move disables moving.
- Tab name: the tab takes the omnigent session title (`tab rename`, which is
  advisory in herdr) and follows later title changes. A tab that already has a
  non-default name, or whose name changed since the bridge last set it, is
  treated as user-named and left alone.

Caveat: `experimental.hide_tabs_with_agents` hides agent-only spaces, so spaces
holding only omnigent panes may disappear from the sidebar spaces list.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

SOURCE = "omnigent-bridge"
AGENT = "omnigent"
HEARTBEAT_SECS = 30
PROJECT_TTL_SECS = 30
MAX_SESSION_PAGES = 20
CLOSE_CONFIRM_TICKS = 2  # consecutive polls a tracked pane must be missing
MAX_WORKERS = 8
NEGATIVE_SOCKET_TTL_SECS = 10
NEW_SESSION_SECS = 30
OPEN_GRACE_SECS = 3  # a session must stay unattached this long before a tab opens for it
OPEN_PER_TICK = 3
LIVE_TTL_SECS = 10  # how long an idle session's runner_online answer is reused
DEFAULT_API = "http://127.0.0.1:6767"
UNRESOLVED_RECHECK_SECS = 5
SIGNATURE_FIELDS = ("terminal_title", "title", "foreground_cwd", "agent", "revision")


def map_status(session):
    if session.get("pending_elicitations_count", 0) > 0:
        return "blocked"
    return "working" if session.get("status") == "running" else "idle"


def session_ended(session):
    return session is None or bool(session.get("archived"))


def parse_attach(argv):
    """Return ("session", id), ("socket", path) or None for an argv."""
    if "attach" not in argv:
        return None
    rest = argv[argv.index("attach") + 1 :]
    if os.path.basename(argv[0]) == "tmux":
        if {"-C", "-CC"} & set(argv[: argv.index("attach")]):
            return None
        for i, token in enumerate(argv):
            if token == "-S" and i + 1 < len(argv):
                return ("socket", argv[i + 1])
            if token.startswith("-S") and len(token) > 2:
                return ("socket", token[2:])
        return None
    if "omnigent" in " ".join(argv[:3]):
        skip = False
        for token in rest:
            if skip:
                skip = False
            elif token == "--server":
                skip = True
            elif not token.startswith("-"):
                return ("session", token)
    return None


def attach_from_process_info(info):
    for proc in info.get("foreground_processes", []):
        found = parse_attach(proc.get("argv") or [])
        if found:
            return found
    return None


def workspace_space(path):
    """Space label for a workspace path: the folder of the main git repository
    (so linked worktrees share their repo's space), else the path's folder name."""
    path = os.path.normpath(path)
    try:
        out = subprocess.run(["git", "-C", path, "rev-parse", "--git-common-dir"],
                             capture_output=True, text=True, timeout=5)
        common = out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        common = ""
    if common and os.path.basename(os.path.normpath(os.path.join(path, common))) == ".git":
        path = os.path.dirname(os.path.normpath(os.path.join(path, common)))
    return os.path.basename(path)


def target_space(session, project_names, default_space, workspace_label=workspace_space):
    """Project name, else the session workspace's folder, else default_space."""
    name = project_names.get(session.get("project_id"))
    if not name and session.get("workspace"):
        name = workspace_label(session["workspace"])
    return name or default_space


DEFAULT_TAB_LABEL = re.compile(r"\d+(:\d{2})?")  # position ("3") or creation time ("09:41")


def may_rename(label, last_set):
    """Whether the bridge may name a tab whose current label is `label`.

    First time: only a default label. Afterwards: only while the label is
    still the one the bridge set, otherwise a user changed it.
    """
    if last_set is not None:
        return label == last_set
    return DEFAULT_TAB_LABEL.fullmatch(label) is not None


class Seq:
    """Strictly increasing microsecond sequence numbers."""

    def __init__(self, clock_ns=time.time_ns):
        self.clock_ns = clock_ns
        self.last = 0

    def next(self):
        self.last = max(self.last + 1, self.clock_ns() // 1000)
        return self.last


class Herdr:
    def __init__(self, binary="herdr"):
        self.binary = binary

    def call(self, *args):
        out = subprocess.run(
            [self.binary, *args], capture_output=True, text=True, timeout=10
        )
        if out.returncode != 0:
            raise RuntimeError(out.stderr.strip() or out.stdout.strip())
        return json.loads(out.stdout)["result"] if out.stdout.strip() else {}

    def panes(self):
        return self.call("pane", "list")["panes"]

    def process_info(self, pane_id):
        return self.call("pane", "process-info", "--pane", pane_id)["process_info"]

    def report(self, pane_id, state, seq):
        self.call("pane", "report-agent", pane_id, "--source", SOURCE,
                  "--agent", AGENT, "--state", state, "--seq", str(seq))

    def release(self, pane_id, seq):
        self.call("pane", "release-agent", pane_id, "--source", SOURCE,
                  "--agent", AGENT, "--seq", str(seq))

    def close(self, pane_id):
        self.call("pane", "close", pane_id)

    def move_tab(self, tab_id, label):
        """Move the whole tab into space `label`; return the tab's new id."""
        result = self.call("tab", "space", label, "--tab", tab_id)
        return result.get("tab", {}).get("tab_id")

    def workspace_id(self, label):
        """Id of the space labelled `label` (case-insensitive), or None."""
        for ws in self.call("workspace", "list")["workspaces"]:
            if (ws.get("label") or "").lower() == label.lower():
                return ws["workspace_id"]
        return None

    def open_attach(self, session_id, workspace_id=None, server=None):
        """Open a background tab running `omnigent attach <id>`."""
        args = ["tab", "create", "--no-focus"]
        if workspace_id:
            args += ["--workspace", workspace_id]
        pane_id = self.call(*args)["root_pane"]["pane_id"]
        cmd = ["omnigent", "attach", session_id] + (["--server", server] if server else [])
        self.call("pane", "run", pane_id, *cmd)

    def tab_label(self, tab_id):
        return self.call("tab", "get", tab_id)["tab"]["label"]

    def rename_tab(self, tab_id, label):
        self.call("tab", "rename", tab_id, label)


class Omnigent:
    def __init__(self, base):
        self.base = base.rstrip("/")

    def get(self, path):
        with urllib.request.urlopen(self.base + path, timeout=5) as resp:
            return json.load(resp)

    def archive(self, session_id):
        req = urllib.request.Request(
            f"{self.base}/v1/sessions/{session_id}", data=b'{"archived": true}',
            method="PATCH", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp.read()

    def sessions(self):
        """All sessions, following cursor pages (the API defaults to 20)."""
        out, path = [], "/v1/sessions?limit=1000"
        for _ in range(MAX_SESSION_PAGES):
            page = self.get(path)
            out += page["data"]
            if not page.get("has_more") or not page.get("last_id"):
                break
            path = f"/v1/sessions?limit=1000&after={page['last_id']}"
        return out

    def session(self, session_id):
        try:
            return self.get(f"/v1/sessions/{session_id}")
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            raise

    def projects(self):
        return {p["id"]: p["name"] for p in self.get("/v1/projects")["data"]}

    def tmux_sockets(self, session_id):
        data = self.get(f"/v1/sessions/{session_id}/resources/terminals")["data"]
        return [d["metadata"]["tmux_socket"] for d in data
                if d.get("metadata", {}).get("tmux_socket")]


class Bridge:
    def __init__(self, herdr, omnigent, default_space="omnigent", move=True,
                 recheck_secs=1.5, clock=time.monotonic, seq=None, sessions_ttl_secs=2.0,
                 tracked_recheck_secs=2.0, open_new=True, attach_server=None):
        self.herdr, self.omnigent = herdr, omnigent
        self.open_new, self.attach_server = open_new, attach_server
        self.shown = set()  # session ids opened by us or ever attached by a pane this run
        self.unattached_since = {}  # session id -> first time seen as an unattached candidate
        self.live_cache = {}  # session id -> (checked_at, runner online)
        self.sessions_ok = False  # the last session list fetch succeeded
        self.default_space, self.move = default_space, move
        self.recheck_secs, self.clock = recheck_secs, clock
        self.sessions_ttl_secs = sessions_ttl_secs
        self.tracked_recheck_secs = tracked_recheck_secs
        self.pane_sigs = {}  # terminal_id -> what `pane list` showed at the last check
        self.seq = seq or Seq()
        self.tracked = {}  # terminal_id -> dict(session, space, state, sent, pane, ...)
        self.skipped = {}  # terminal_id -> time before which it is not rechecked
        self.missing = {}  # terminal_id -> consecutive polls a tracked pane was absent
        self.project_names, self.projects_at = {}, None
        self.workspace_labels = {}  # workspace path -> space label (git is run once per path)
        self.sessions_cache, self.sessions_at = [], None
        self.session_sockets = {}  # session id -> (fetched_at, [realpath sockets])

    def log(self, msg):
        print(msg, file=sys.stderr, flush=True)

    def pmap(self, fn, items):
        items = list(items)
        if len(items) < 2:
            return [fn(i) for i in items]
        with ThreadPoolExecutor(max_workers=min(len(items), MAX_WORKERS)) as pool:
            return list(pool.map(fn, items))

    def refresh_projects(self):
        now = self.clock()
        if self.projects_at is not None and now - self.projects_at <= PROJECT_TTL_SECS:
            return
        self.projects_at = now  # failures and unknown ids also wait for the TTL
        try:
            self.project_names = self.omnigent.projects()
        except Exception as err:
            self.log(f"projects: {err}")

    def workspace_label(self, path):
        if path not in self.workspace_labels:
            self.workspace_labels[path] = workspace_space(path)
        return self.workspace_labels[path]

    def sessions(self, force=False):
        now = self.clock()
        if force or self.sessions_at is None or now - self.sessions_at >= self.sessions_ttl_secs:
            self.sessions_at = now  # a failing API is retried after the TTL too
            try:
                self.sessions_cache = self.omnigent.sessions()
                self.sessions_ok = True
            except Exception as err:
                self.sessions_ok = False
                self.log(f"sessions: {err}")
        return self.sessions_cache

    def sockets_of(self, session, now):
        """Real paths of the session's tmux sockets, cached per session."""
        cached = self.session_sockets.get(session["id"])
        is_new = time.time() - session.get("created_at", 0) < NEW_SESSION_SECS
        if cached and not is_new and (cached[1] or now - cached[0] < NEGATIVE_SOCKET_TTL_SECS):
            return cached[1]
        try:
            sockets = [os.path.realpath(s) for s in self.omnigent.tmux_sockets(session["id"])]
        except Exception:
            sockets = []
        self.session_sockets[session["id"]] = (now, sockets)
        return sockets

    def resolve_session(self, attach, now):
        kind, value = attach
        if kind == "session":
            return value
        wanted = os.path.realpath(value)
        for force in (False, True):  # a just-created session may not be listed yet
            live = [s for s in self.sessions(force) if not session_ended(s)]
            hits = self.pmap(lambda s: wanted in self.sockets_of(s, now), live)
            for session, hit in zip(live, hits):
                if hit:
                    return session["id"]
        return None

    def scan(self, pane):
        """Return (terminal_id, attach); attach is False when process-info failed."""
        try:
            return pane["terminal_id"], attach_from_process_info(
                self.herdr.process_info(pane["pane_id"]))
        except Exception as err:
            self.log(f"process-info {pane['pane_id']}: {err}")
            return pane["terminal_id"], False

    def tick(self):
        now = self.clock()
        by_id = {s["id"]: s for s in self.sessions()}
        self.refresh_projects()
        panes = {p["terminal_id"]: p for p in self.herdr.panes()}

        self.reap_closed(panes)
        for terminal_id in [t for t in self.skipped if t not in panes]:
            del self.skipped[terminal_id]

        for terminal_id in [t for t in self.pane_sigs if t not in panes]:
            del self.pane_sigs[terminal_id]

        # process-info is a subprocess plus a process-tree walk, so panes are
        # only checked when `pane list` shows something changed (a shell
        # running a command usually retitles the pane) or a slow fallback is due.
        due = []
        for terminal_id, pane in panes.items():
            sig = tuple(pane.get(k) for k in SIGNATURE_FIELDS)
            entry = self.tracked.get(terminal_id)
            if sig != self.pane_sigs.get(terminal_id):
                due.append(pane)
            elif entry is not None:
                if now - entry["checked"] >= self.tracked_recheck_secs:
                    due.append(pane)
            elif now >= self.skipped.get(terminal_id, -1e9):
                due.append(pane)
            self.pane_sigs[terminal_id] = sig
        attaches = dict(self.pmap(self.scan, due))
        scan_failed = False in attaches.values()

        for terminal_id, pane in panes.items():
            entry = self.tracked.get(terminal_id)
            if terminal_id in attaches:
                attach = attaches[terminal_id]
                if attach is False:  # process-info failed, already logged
                    continue
                if entry is not None:
                    entry["checked"] = now
            elif entry is not None:
                attach = entry["attach"]  # not due: no change since the last check
            else:
                continue
            if entry is not None and attach is not None and attach != entry["attach"]:
                if self.resolve_session(attach, now) != entry["session"]:
                    self.release(terminal_id, entry, pane["pane_id"])
                    del self.tracked[terminal_id]
                    entry = None  # re-attached elsewhere: map as new
            if entry is None:
                session_id = self.resolve_session(attach, now) if attach else None
                if session_id is None:
                    # an attach that maps to no session is retried less eagerly
                    wait = UNRESOLVED_RECHECK_SECS if attach else self.recheck_secs
                    self.skipped[terminal_id] = now + wait
                    if pane.get("agent") == AGENT:  # claim left by an earlier run
                        self.release(terminal_id, {"state": AGENT, "released": False,
                                                   "session": None}, pane["pane_id"])
                    continue
                entry = self.tracked[terminal_id] = {
                    "session": session_id, "attach": attach, "space": object(), "state": None,
                    "sent": 0, "pane": pane["pane_id"], "released": False,
                    "tab_label": None, "title_locked": False, "checked": now,
                    "live": False}
                self.skipped.pop(terminal_id, None)
                self.shown.add(session_id)
            elif attach is None:
                self.release(terminal_id, entry, pane["pane_id"])
                del self.tracked[terminal_id]
                self.skipped[terminal_id] = now + self.recheck_secs
                continue
            entry["attach"] = attach
            session = by_id.get(entry["session"])
            if session is None:  # absent from the list is not proof it ended
                try:
                    session = self.omnigent.session(entry["session"])
                except Exception as err:
                    self.log(f"session {entry['session']}: {err}")
                    if entry["state"] is not None:
                        continue
                    # first sight and the API is not answering: claim now from
                    # what argv told us, refine when the API is back
                    session = {"id": entry["session"], "optimistic": True}
            self.sync(terminal_id, entry, pane, session, now)

        if self.open_new and panes and self.sessions_ok and not scan_failed:
            self.open_unattached(now)

    def is_live(self, session, now):
        """Whether `omnigent attach` could join the session. The list does not
        carry runner_online, so an idle session costs one GET, reused briefly."""
        if session.get("status") in ("running", "waiting") or session.get("pending_elicitations_count", 0) > 0:
            return True
        checked = self.live_cache.get(session["id"])
        if checked is None or now - checked[0] >= LIVE_TTL_SECS:
            try:
                detail = self.omnigent.session(session["id"]) or {}
            except Exception as err:
                self.log(f"session {session['id']}: {err}")
                return False
            checked = self.live_cache[session["id"]] = (now, bool(detail.get("runner_online")))
        return checked[1]

    def open_unattached(self, now):
        """Open a background tab for each live top-level session no pane shows."""
        attached = {e["session"] for e in self.tracked.values()}
        candidates = {}
        for s in self.sessions_cache:
            if (s["id"] in self.shown or s["id"] in attached or session_ended(s)
                    or s.get("parent_session_id") or s.get("status") == "failed"):
                continue
            candidates[s["id"]] = s
        for sid in [i for i in self.unattached_since if i not in candidates]:
            del self.unattached_since[sid]
        opened = 0
        for sid, s in candidates.items():
            since = self.unattached_since.setdefault(sid, now)
            if now - since < OPEN_GRACE_SECS or opened >= OPEN_PER_TICK:
                continue
            if self.is_live(s, now):
                opened += 1
                self.open_session(s)

    def open_session(self, session):
        sid = session["id"]
        self.shown.add(sid)  # a failed open is not retried either: no tab spam
        workspace = None
        if self.move:
            try:
                workspace = self.herdr.workspace_id(
                    target_space(session, self.project_names, self.default_space,
                                 self.workspace_label))
            except Exception as err:
                self.log(f"workspaces: {err}")
        try:
            self.herdr.open_attach(sid, workspace, self.attach_server)
            self.log(f"opened a tab for session {sid}")
        except Exception as err:
            self.log(f"open {sid}: {err}")

    def reap_closed(self, panes):
        """Archive the session of each tracked pane the user closed in herdr."""
        if not panes:  # server stopping or restoring: absence proves nothing
            self.missing.clear()
            return
        for terminal_id in list(self.tracked):
            if terminal_id in panes:
                self.missing.pop(terminal_id, None)
                continue
            self.missing[terminal_id] = self.missing.get(terminal_id, 0) + 1
            if self.missing[terminal_id] >= CLOSE_CONFIRM_TICKS:
                del self.missing[terminal_id]
                self.archive_closed(self.tracked.pop(terminal_id))

    def archive_closed(self, entry):
        try:
            session = self.omnigent.session(entry["session"])
            if session_ended(session):  # already archived or gone: nothing to do
                return
            self.omnigent.archive(entry["session"])
            self.log(f"archived session {entry['session']} (pane closed)")
        except Exception as err:
            self.log(f"archive {entry['session']}: {err}")

    def close_archived(self, terminal_id, entry, pane_id):
        """Close the pane of a session archived in omnigent. The pane is
        forgotten first so its disappearance is not taken for a user close."""
        del self.tracked[terminal_id]
        self.skipped[terminal_id] = self.clock() + self.recheck_secs
        try:
            self.herdr.close(pane_id)
            self.log(f"closed {pane_id} (session {entry['session']} archived)")
        except Exception as err:
            self.log(f"close {pane_id}: {err}")

    def release(self, terminal_id, entry, pane_id):
        if entry["state"] is None or entry["released"]:
            return
        try:
            self.herdr.release(pane_id, self.seq.next())
            self.log(f"released {pane_id} (session {entry['session']})")
        except Exception as err:
            self.log(f"release {pane_id}: {err}")
        entry["released"], entry["state"] = True, None

    def sync(self, terminal_id, entry, pane, session, now):
        pane_id = pane["pane_id"]
        if session_ended(session):
            self.release(terminal_id, entry, pane_id)
            if entry["live"] and session is not None:  # archived (not deleted) while tracked
                self.close_archived(terminal_id, entry, pane_id)
            return
        entry["live"], entry["released"] = True, False
        # Claim first: the tab move and rename below take extra round trips and
        # must not delay the agent showing up.
        state = map_status(session)
        if state != entry["state"] or now - entry["sent"] >= HEARTBEAT_SECS:
            try:
                self.herdr.report(pane_id, state, self.seq.next())
                entry["state"], entry["sent"] = state, now
            except Exception as err:
                self.log(f"report {pane_id}: {err}")
        if session.get("optimistic"):
            return  # no project or title known yet
        tab_id = pane["tab_id"]
        if self.move:
            label = target_space(session, self.project_names, self.default_space,
                                 self.workspace_label)
            if label != entry["space"]:
                tab_id = self.move_tab(pane, label) or tab_id
                entry["space"] = label
        self.sync_title(entry, tab_id, session)

    def move_tab(self, pane, label):
        """Move the pane's whole tab into the space `label`; return the tab id."""
        try:
            new_id = self.herdr.move_tab(pane["tab_id"], label)
            if new_id and new_id != pane["tab_id"]:
                self.log(f"moved tab {pane['tab_id']} -> {new_id} space {label!r}")
            return new_id
        except Exception as err:
            self.log(f"move {pane['tab_id']}: {err}")
            return None

    def sync_title(self, entry, tab_id, session):
        """Name the tab after the session title unless the user named it."""
        title = (session.get("title") or "").strip()
        if not title or entry["title_locked"] or title == entry["tab_label"]:
            return
        try:
            label = self.herdr.tab_label(tab_id)
            if label != title:
                if not may_rename(label, entry["tab_label"]):
                    entry["title_locked"] = True
                    return
                self.herdr.rename_tab(tab_id, title)
            entry["tab_label"] = title
        except Exception as err:
            self.log(f"rename {tab_id}: {err}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--api", default=os.environ.get("OMNIGENT_API", DEFAULT_API))
    parser.add_argument("--interval", type=float, default=0.5)
    parser.add_argument("--recheck", type=float, default=1.5,
                        help="fallback seconds between process-info checks of unchanged unmapped panes")
    parser.add_argument("--sessions-ttl", type=float, default=2.0,
                        help="seconds the omnigent session list is cached")
    parser.add_argument("--default-space",
                        default=os.environ.get("OMNIGENT_BRIDGE_DEFAULT_SPACE", "omnigent"))
    parser.add_argument("--no-move", action="store_true")
    parser.add_argument("--no-open", action="store_true",
                        help="do not open tabs for omnigent sessions without a pane")
    parser.add_argument("--herdr", default="herdr")
    parser.add_argument("--once", action="store_true", help="run a single poll and exit")
    args = parser.parse_args(argv)
    bridge = Bridge(Herdr(args.herdr), Omnigent(args.api), args.default_space,
                    not args.no_move, args.recheck, sessions_ttl_secs=args.sessions_ttl,
                    open_new=not args.no_open,
                    attach_server=None if args.api.rstrip("/") == DEFAULT_API else args.api)
    while True:
        try:
            bridge.tick()
        except Exception as err:
            bridge.log(f"tick failed: {err}")
        if args.once:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
