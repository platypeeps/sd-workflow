"""The programs that stand in for GitHub and the reviewer in a sample (`sample_walk`), and in the tests of `sd-ship`.

`ShipDouble` answers the GitHub calls `sd-ship` makes from a `FixtureRemote`, a real bare repository. Its `gh` is
`SHIM`, `git_transport` sends Git's network verbs to the bare repository, and `CODEX` is a reviewer that runs no
model. Nothing here reaches the network. A test changes a `ShipDouble` attribute to make GitHub answer another way.
"""

from __future__ import annotations

import json
import pathlib
import re
import shlex
import threading
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

from sd_db.testing.github import GitHubDouble
from sd_db.testing.remote import RemoteRefusal, _git

#: The head a lagging pull object still reports: the pre-push one on #1145.
LAGGING_HEAD = "a3b265f4" * 5


class ShipDouble(GitHubDouble):
    """Adds precisely the write/read surfaces this adapter calls to the shared double."""
    def __init__(self, remote):
        super().__init__(remote)
        # `serve_forever` polls for shutdown every 0.5 s by default, so every
        # `close` in cleanup waited up to half a second: about a quarter of
        # this module's wall clock (sd:1605). Same server, shorter poll.
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        self.admin = True
        #: sd:12222: the token's push right, the repository's fork flag, and a
        #: repository read that carries no permissions at all.
        self.push = True
        self.fork = False
        #: Other repositories the double answers `GET /repos/{slug}` for, by
        #: slug, and the bare repository each head owner pushes to (sd:12074).
        self.repositories: dict[str, dict] = {}
        self.fork_paths: dict[str, pathlib.Path] = {}
        self.no_permissions = False
        #: What GitHub answers a token that does not administer the repository for classic protection: 404, or
        #: 403 (sd:12222). `branch_refusal` is the branch read failing; it otherwise says `protection.enabled`.
        self.classic_status = 404
        self.branch_refusal = None
        #: The branch read as GitHub documents it: `protection` without `enabled` (sd:12222 review).
        self.branch_documented = False
        self.moved = False
        self.lose_merge = False
        #: Raised by the merge `PUT` before it merges anything: a GitHub fault, not a lost answer (sd:12215).
        self.fail_merge = None
        self.lose_create = False
        self.no_create_result = False
        self.statuses = []
        #: Workflow runs `GET /actions/runs` serves, filtered by the query's
        #: `head_sha` and `event` as GitHub filters them (sd:1110).
        self.workflow_runs = []
        self.review_payload: dict[str, list] = {"reviews": [], "comments": []}
        self.review_sequences: dict[str, list] = {"reviews": [], "comments": []}
        self.copilot_requests = []
        self.copilot_pending = set()
        self.copilot_requested_login = "copilot-pull-request-reviewer[bot]"
        self.lose_copilot_request = False
        #: GitHub takes the request, then the answer is lost: a 502 (sd:10207).
        self.ambiguous_copilot_request = False
        self.create_draft = False
        #: What `GET /rules/branches/{b}` and `GET /rulesets/{id}` answer: no
        #: ruleset unless a test says so, the way the fixture's `main` had no
        #: classic protection before sd:1110 said so (sd:1327).
        self.rules = []
        self.rulesets = {}
        #: How many `GET /pulls/{n}` reads still answer the pre-push head, the
        #: way GitHub does for a second or so after a push lands (sd:1394).
        self.lagging_pull_reads = 0
        #: How many `GET /pulls/{n}` reads answer `mergeable_state: blocked`
        #: after a status post, the way GitHub did on #580 while it recomputed
        #: the merge rules for a just-posted `sd/local-gate` (sd:2050).
        self.blocked_after_status = 0
        self.blocked_pull_reads = 0
        #: What `GET /pulls/{n}/files` answers, by pull number (sd:1151).
        self.pull_files = {}
        #: The review threads `POST /graphql` pages a hundred at a time, and
        #: what it answers instead when a test sets one (sd:3098).
        self.review_threads = []
        self.threads_answer = None
        #: The `reviewDecision` a `POST /graphql` readiness query answers, or the
        #: refusal it raises: GitHub's own count under its stale-review rules.
        self.review_decision = "REVIEW_REQUIRED"

    def _pull(self, pull):
        head = getattr(pull, "merged_head", None) or pull.head_sha(self.remote)
        return {"number": pull.number, "title": pull.title, "body": pull.body, "user": {"login": pull.author},
                "state": "closed" if pull.state == "MERGED" else pull.state.lower(),
                "merged": pull.state == "MERGED", "draft": pull.draft, "closed_at": getattr(pull, "closed_at", None),
                # GitHub's pull rows always carry merged_at: null until a merge (lane review of sd:13020).
                "merged_at": ((pull.merged_at or getattr(pull, "closed_at", None) or "2026-01-01T00:00:00Z")
                              if pull.state == "MERGED" else None),
                "html_url": f"https://github.com/{self.remote.slug}/pull/{pull.number}",
                "head": {"ref": pull.head, "sha": head,
                         "repo": {"full_name": getattr(pull, "head_repo", self.remote.slug)}},
                "base": {"ref": pull.base},
                "requested_reviewers": ([{"login": self.copilot_requested_login}]
                                          if pull.number in self.copilot_pending else []),
                "mergeable": pull.mergeable == "MERGEABLE",
                "mergeable_state": pull.merge_state_status.lower(), "merge_commit_sha": pull.merge_commit_sha}

    def _route(self, method, path, body):
        query = parse_qs(urlsplit(path).query)
        path = urlsplit(path).path
        prefix = f"/repos/{self.remote.slug}"
        if method == "GET" and path == "/user":
            return 200, {"login": "fixture"}
        if method == "GET" and path == prefix:
            code, value = super()._route(method, path, body)
            value.update(allow_squash_merge=True, allow_rebase_merge=True, allow_merge_commit=True)
            value["permissions"]["admin"] = self.admin
            value["permissions"]["push"] = self.push
            value["fork"] = self.fork
            if self.no_permissions:
                del value["permissions"]
            return code, value
        if method == "GET" and path.removeprefix("/repos/") in self.repositories:
            return 200, self.repositories[path.removeprefix("/repos/")]
        if method == "GET" and path == f"{prefix}/collaborators":
            page = int(query.get("page", [1])[0])
            return 200, self.remote.collaborators[(page - 1) * 100:page * 100]
        if path == f"{prefix}/pulls":
            if method == "POST":
                if self.no_create_result:
                    raise RemoteRefusal(503, "create transport failed")
                owner, _, ref = body["head"].rpartition(":")
                pull = self.remote.open_pull_request(ref, base=body["base"], title=body["title"], body=body["body"])
                if owner:  # a fork's branch, `owner:branch`: its head is the fork's
                    fork = self.fork_paths[owner]
                    pull.head_repo = f"{owner}/{self.remote.slug.split('/')[1]}"
                    pull.head_sha = lambda _remote, ref=ref: _git(fork, "rev-parse", ref)
                pull.draft = self.create_draft
                pull.checks = [{"name": "check", "status": "completed", "conclusion": "success",
                                "head_sha": pull.head_sha(self.remote), "app": {"id": 7}}]
                if self.lose_create:
                    raise RemoteRefusal(503, "create response lost")
                return 201, self._pull(pull)
            # GitHub filters by `state` and defaults to open (sd:2656).
            wanted = query.get("state", ["open"])[0]
            pulls = [self._pull(pull) for pull in self.remote.pull_requests.values()]
            return 200, [pull for pull in pulls if wanted == "all" or pull["state"] == wanted]
        if method == "POST" and path.startswith(f"{prefix}/pulls/") and path.endswith("/requested_reviewers"):
            number = int(path.split("/")[-2])
            if self.lose_copilot_request:
                raise RemoteRefusal(422, "review request transport failed")
            self.copilot_requests.append({"number": number, "body": body})
            self.copilot_pending.add(number)
            if self.ambiguous_copilot_request:
                raise RemoteRefusal(502, "review request answer lost")
            return 201, self._pull(self.remote.pull(number))
        if method == "POST" and path.startswith(f"{prefix}/statuses/"):
            # The local gate's write (sd:1843), newest first as GitHub lists.
            record = {**body, "sha": path.rsplit("/", 1)[1], "creator": {"login": "fixture"}}
            self.statuses.insert(0, record)
            self.blocked_pull_reads = self.blocked_after_status
            return 201, record
        if path.endswith("/statuses"):
            return 200, self.statuses
        # GitHub's address, spelled without its slash: `test_classic_retired` reads one with it as a link to a retired page.
        if method == "GET" and path.endswith("protection") and isinstance(self.remote.protection, RemoteRefusal):
            raise self.remote.protection  # a 403 or 5xx, which is not "absent" (sd:1110)
        if method == "GET" and path.endswith("protection") and not self.admin:
            # GitHub shows classic protection to an administrator alone, whether or not there is any (sd:12222).
            raise RemoteRefusal(self.classic_status, "Not Found" if self.classic_status == 404
                                else "Must have admin rights to Repository.")
        if method == "GET" and re.fullmatch(re.escape(prefix) + r"/branches/[^/]+", path):
            if self.branch_refusal is not None:
                raise self.branch_refusal
            classic = isinstance(self.remote.protection, dict)
            checks = (self.remote.protection or {}).get("required_status_checks") or {} if classic else {}
            summary: dict[str, object] = {"required_status_checks": {
                "enforcement_level": "non_admins" if classic else "off",
                "contexts": checks.get("contexts", []), "checks": checks.get("checks", [])}}
            if not self.branch_documented:
                summary["enabled"] = classic
            return 200, {"name": path.rsplit("/", 1)[1], "protected": classic or bool(self.rules),
                         "protection": summary}
        if method == "GET" and "/rules/branches/" in path:
            # Paged as the endpoint pages: thirty a page unless asked otherwise.
            size, page = int(query.get("per_page", [30])[0]), int(query.get("page", [1])[0])
            return 200, self.rules[(page - 1) * size:page * size]
        if method == "GET" and "/rulesets/" in path:
            ruleset_id = int(path.rsplit("/", 1)[1])
            if ruleset_id not in self.rulesets:
                raise RemoteRefusal(404, f"no ruleset {ruleset_id}")
            return 200, self.rulesets[ruleset_id]
        if method == "GET" and path == f"{prefix}/actions/runs":
            wanted_sha = query.get("head_sha", [None])[0]
            wanted_event = query.get("event", [None])[0]
            runs = [run for run in self.workflow_runs
                    if (wanted_sha is None or run.get("head_sha") == wanted_sha)
                    and (wanted_event is None or run.get("event") == wanted_event)]
            return 200, {"total_count": len(runs), "workflow_runs": runs}
        if method == "POST" and path == "/graphql" and "reviewDecision" in body["query"]:
            if isinstance(self.review_decision, RemoteRefusal):
                raise self.review_decision
            if isinstance(self.review_decision, dict):
                return 200, {"data": {"repository": {"pullRequest": self.review_decision}}}
            pull = self.remote.pull(body["variables"]["number"])
            return 200, {"data": {"repository": {"pullRequest": {
                "number": pull.number, "state": pull.state, "headRefOid": pull.head_sha(self.remote),
                "reviewDecision": self.review_decision, "mergeStateStatus": pull.merge_state_status,
                "commits": {"nodes": []}}}}}
        if method == "POST" and path == "/graphql":
            if isinstance(self.threads_answer, RemoteRefusal):
                raise self.threads_answer
            if self.threads_answer is not None:
                return 200, self.threads_answer
            start = int(body["variables"]["after"] or 0)
            nodes = self.review_threads[start:start + 100]
            return 200, {"data": {"repository": {"pullRequest": {"reviewThreads": {
                "pageInfo": {"hasNextPage": start + 100 < len(self.review_threads),
                             "endCursor": str(start + len(nodes))},
                "nodes": nodes}}}}}
        # Reviews and review comments: empty unless a test says otherwise.
        if method == "GET" and path.startswith(f"{prefix}/pulls/") and path.endswith("/files"):
            return 200, [{"filename": name} for name in self.pull_files.get(int(path.split("/")[-2]), [])]
        if method == "GET" and path.startswith(f"{prefix}/pulls/") and path.rsplit("/", 1)[1] in self.review_payload:
            kind = path.rsplit("/", 1)[1]
            sequence = self.review_sequences[kind]
            if sequence:
                return 200, sequence.pop(0) if len(sequence) > 1 else sequence[0]
            return 200, self.review_payload[kind]
        if method == "GET" and path.startswith(f"{prefix}/pulls/"):
            value = self._pull(self.remote.pull(int(path.rsplit("/", 1)[1])))
            if self.lagging_pull_reads:
                self.lagging_pull_reads -= 1
                value["head"]["sha"] = LAGGING_HEAD
            if self.blocked_pull_reads:
                self.blocked_pull_reads -= 1
                value["mergeable_state"] = "blocked"
            return 200, value
        if method == "PUT" and path.endswith("/merge"):
            number = int(path.split("/")[-2])
            if self.fail_merge is not None:
                raise self.fail_merge
            pull = self.remote.pull(number)
            if self.moved:
                self.remote.commit_on(pull.head, "raced\n\nAuthored-with: human", files={"raced.py": "changed\n"})
            pull.merged_head = pull.head_sha(self.remote)
            if "commit_title" in body:  # a rebase takes no message (sd:6790)
                pull.title = body["commit_title"] + "\n\n" + body["commit_message"]
            commit = self.remote.merge(number, sha=body["sha"], method=body["merge_method"])
            if self.lose_merge:
                raise RemoteRefusal(503, "merge response lost")
            return 200, {"merged": True, "sha": commit}
        return super()._route(method, path, body)

    def _handler(self):
        double = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def serve(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                status, value = double.answer(self.command, self.path, json.loads(raw) if raw else None, "gh")
                data = json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = serve
            do_POST = serve
            do_PUT = serve
        return Handler


#: The fixture `gh`. It answers the way the real one does: the body on stdout,
#: and with `--include` the response line and headers ahead of it, on a
#: refusal too (`HTTP/2.0 404 Not Found` then the JSON), which is what
#: `GitHub.api_status` reads the status from. Exit 1 on a non-2xx, as gh.
#:
#: It speaks HTTP/1.0 over a bare socket rather than through urllib: every
#: `gh` call starts this interpreter, and importing urllib.request cost about
#: twenty of the fifty milliseconds a call took (sd:1605). The double's
#: handler is HTTP/1.0 too, so the answer ends when the server closes.
SHIM = '''#!/usr/bin/env python3
import json,os,socket,sys
args=sys.argv[1:]
assert args[0]=='api',args
include='--include' in args
args=[a for a in args if a!='--include']
path=args[1]
method=args[args.index('--method')+1]
data=sys.stdin.read().encode() if '--input' in args else b''
host,port=os.environ['SHIP_DOUBLE'].split('//',1)[1].rsplit(':',1)
head='%s /%s HTTP/1.0\\r\\nHost: %s:%s\\r\\nContent-Type: application/json\\r\\nContent-Length: %d\\r\\n\\r\\n' % (method,path,host,port,len(data))
chunks=[]
with socket.create_connection((host,int(port))) as connection:
 connection.sendall(head.encode()+data)
 while True:
  chunk=connection.recv(65536)
  if not chunk: break
  chunks.append(chunk)
response,_,body=b''.join(chunks).partition(b'\\r\\n\\r\\n')
_,status,reason=(response.split(b'\\r\\n',1)[0].decode()+'  ').split(' ',2)
status,reason,body=int(status),reason.strip(),body.decode()
def emit(status,reason,body):
 if include: print('HTTP/2.0 %d %s\\nContent-Type: application/json\\n' % (status,reason))
 print(body)
emit(status,reason,body)
if not 200<=status<300:
 message=json.loads(body).get('message','') if body.startswith('{') else ''
 print('gh: %s (HTTP %d)' % (message,status),file=sys.stderr);sys.exit(1)
'''


def git_transport(binary: str, remote: pathlib.Path, url: str) -> str:
    """Keep real Git and local transport without starting Python for every call."""
    network = shlex.join([binary, "-c", f"url.{remote}.insteadOf={url}"])
    return (
        '#!/bin/sh\nfor arg in "$@"; do\n'
        '  case "$arg" in\n'
        f'    fetch|push|ls-remote) exec {network} "$@" ;;\n'
        '  esac\ndone\n'
        f'exec {shlex.quote(binary)} "$@"\n'
    )


#: Codex as `sd-review` runs it: a version, the skill probe's render, and an answer about `sum.py` as the checkout holds
#: it: one finding while the total is 1, none once the file adds the amounts, and one if it holds neither change.
CODEX = '''#!{python}
import json, pathlib, sys
argv = sys.argv[1:]
if argv[:1] == ["exec"]:
    word = sys.stdin.read().rpartition("Read probe: ")[2].strip()  # returned, or the answer counts as no review
    subject = pathlib.Path(argv[argv.index("-C") + 1], "sum.py").read_text()  # Codex reads the checkout itself
    said = "the total is wrong" if "total = 1" in subject else "" if "sum(" in subject else "the change did not arrive"
    pathlib.Path(argv[argv.index("--output-last-message") + 1]).write_text(json.dumps({{"findings": [
        {{"path": "sum.py", "line": 1, "severity": "high", "summary": said, "family": "correctness",
          "evidence": "python3 -i sum.py leaves total at 1, sum.py:1", "instances": ["sum.py:1"], "base": "lacks"}}] if said else [],
        "read_word": word, "verdicts": [] if said else [{{"id": "B1", "verdict": "fixed", "evidence": "sum.py:1 adds the amounts"}}]}}))
elif argv[:2] == ["debug", "prompt-input"]:
    print(json.dumps([{{"type": "message", "role": "developer", "content": [{{"type": "input_text", "text": "none"}}]}}]))
else:
    print("codex-cli 0.0.0")
'''
