"""Whole runs of the real ``fresearch`` command, with faults.

Each run is its own process, so it can be killed or started twice. Firecrawl, the
model and the embedding service are scripted stand-ins served by the test; the
databases are throwaway ones.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from firecrawl_skill.research_store.postgres import connect, migrate

REPO = Path(__file__).resolve().parents[2]
TEST_DSN = os.environ.get("RESEARCH_STORE_TEST_DATABASE_URL") or ""
pytestmark = pytest.mark.skipif(
    not TEST_DSN, reason="requires repository-sanctioned disposable PostgreSQL"
)
CLOSED = "http://127.0.0.1:1"
RUN_SECONDS = 90
REACH_SECONDS = 30

FAKE_FIRECRAWL = """#!{python}
import json, sys, urllib.request
request = urllib.request.Request("{url}/firecrawl", json.dumps(sys.argv[1:]).encode())
reply = json.load(urllib.request.urlopen(request, timeout=60))
if "error" in reply:
    sys.exit(reply["error"])
print(json.dumps(reply))
"""


def _json_after(prompt: str, marker: str = "") -> Any:
    text = prompt[prompt.index(marker) + len(marker) :].lstrip()
    return json.JSONDecoder().raw_decode(text)[0]


class World:
    """What the outside services know, and what happened to them.

    ``rounds`` lists the pages each successive search round finds. A page is a
    ``(url, sentence)`` pair, and a question is answered by a page that contains
    its answer. ``only_for`` limits a page to searches that mention some text.
    """

    def __init__(
        self,
        answers: dict[str, str],
        rounds: list[dict[str, str]],
        only_for: dict[str, str] | None = None,
    ):
        self.only_for = only_for or {}
        self.answers = answers
        self.rounds = rounds
        self.pages = {url: text for found in rounds for url, text in found.items()}
        self.events: Counter[str] = Counter()
        self.bad_plans = 0
        self.official_rounds = 99
        self.rejected_drafts = 0
        self.down: set[str] = set()
        self.failing_search = ""
        self.unreadable: set[str] = set()
        self._lock = threading.Lock()
        self._stop_at: tuple[str, int] | None = None
        self._reached = threading.Event()
        self._release = threading.Event()

    def stop_at(self, event: str, count: int = 1) -> None:
        """Hold the ``count``-th request of this kind until ``release``."""
        self._reached.clear()
        self._release.clear()
        self._stop_at = (event, self.events[event] + count)

    def wait_until_stopped(self) -> bool:
        return self._reached.wait(REACH_SECONDS)

    def pause_next(self, event: str, first: Callable[[], Any] = lambda: None) -> Any:
        """Let the held request go once another process is held at ``event``.

        ``first`` is called in between, and its result is returned.
        """
        released = self._release
        with self._lock:
            self._reached, self._release = threading.Event(), threading.Event()
            self._stop_at = (event, self.events[event] + 1)
        assert self.wait_until_stopped()
        result = first()
        released.set()
        return result

    def release(self) -> None:
        self._stop_at = None
        self._release.set()

    def seen(self, event: str) -> None:
        with self._lock:
            self.events[event] += 1
            held = self._stop_at == (event, self.events[event])
            reached, release = self._reached, self._release
        if held:
            reached.set()
            release.wait(RUN_SECONDS)
        if event in self.down:
            raise RuntimeError("simulated outage")

    def firecrawl(self, argv: list[str]) -> dict[str, Any]:
        if argv[0] in self.down:
            self.events[f"refused {argv[0]}"] += 1
            return {"error": "Error: connect ECONNREFUSED 127.0.0.1:3002"}
        if argv[0] == "search":
            self.seen("search")
            query = argv[1]
            if self.failing_search and self.failing_search in query:
                return {"error": "Error: Request failed with status code 500"}
            number = int(query.rsplit(" ", 1)[1]) if query[-1].isdigit() else 1
            found = self.rounds[min(number, len(self.rounds)) - 1]
            web = [
                {"url": url, "title": url, "description": text[:80]}
                for url, text in found.items()
                if self.only_for.get(url, "") in query
            ]
            return {"success": True, "data": {"web": web}}
        url = argv[1]
        self.seen("scrape")
        self.events[f"scrape {url}"] += 1
        if url in self.unreadable:
            return {"error": "Error: the page could not be read"}
        return {
            "markdown": f"# Reference manual\n\n{self.pages[url]}\n\n" + FILLER,
            "metadata": {
                "sourceURL": url,
                "url": url,
                "statusCode": 200,
                "contentType": "text/html",
            },
        }

    def model(self, body: dict[str, Any]) -> dict[str, Any]:
        schema = body["response_format"]["json_schema"]["schema"]["properties"]
        prompt = body["messages"][-1]["content"]
        for field, step in (
            ("research_questions", self._intent),
            ("queries", self._plan),
            ("labels", self._labels),
            ("claims", self._claims),
            ("evaluations", self._bindings),
        ):
            if field in schema:
                self.seen(step.__name__.strip("_"))
                return step(prompt)
        for field, write in (
            ("outline_sections", self._outline),
            ("report_sections", self._draft),
            ("validation_results", self._citations),
        ):
            if field in schema:
                self.seen(write.__name__.strip("_"))
                return write(prompt, schema)
        raise AssertionError(f"unexpected model step: {sorted(schema)}")

    def _intent(self, _prompt: str) -> dict[str, Any]:
        temporal = dict.fromkeys(
            (
                "relative_quantity",
                "relative_unit",
                "freshness_basis",
                "publication_start",
                "publication_end",
                "event_start",
                "event_end",
                "as_of",
            )
        )
        return {
            "schema_version": "smart-objective-intent-v2",
            "objective": "__BOUND_BY_CONTROLLER__",
            "research_questions": list(self.answers),
            "entities": [],
            "jurisdictions": [],
            "user_constraints": [],
            "exact_source_requirements": [],
            "temporal": {
                **temporal,
                "kind": "none",
                "temporal_basis": "none",
                "uncertainty": "none",
                "rationale": "no dates",
            },
            "assumptions": [],
            "ambiguities": [],
        }

    def _plan(self, prompt: str) -> dict[str, Any]:
        spec = _json_after(prompt, "ResearchSpec: ")
        number = self.events["planned round"] + 1
        queries = [
            {
                "query": f"{question['text'].rstrip('?')} round {number}",
                "facet": "answer",
                "target_question_ids": [question["question_id"]],
                "target_claim_ids": [],
                "intended_source_class": "documentation",
                "expected_organizations": [],
                "expected_contribution": "the answer",
            }
            for question in spec["questions"]
        ]
        if self.bad_plans:
            self.bad_plans -= 1
            # A real model copied this ID here. It is in the prompt but is no claim.
            wrong = spec["completion_criteria"][0]["criterion_id"]
            queries[0]["target_claim_ids"] = [wrong]
        else:
            self.events["planned round"] += 1
        return {"schema_version": "search-query-proposal-v1", "queries": queries}

    def _labels(self, prompt: str) -> dict[str, Any]:
        spec = _json_after(prompt, "ResearchSpec:")
        return {
            "schema_version": "candidate-semantic-labels-v1",
            "labels": [
                {
                    "candidate_id": card["candidate_id"],
                    "relevance": "high",
                    "source_suitability": "primary",
                    "target_question_ids": [
                        q["question_id"] for q in spec["questions"]
                    ],
                    "evidence_role": "direct",
                    "rationale": "",
                }
                for card in _json_after(prompt, "Candidate cards:")
            ],
        }

    def _claims(self, prompt: str) -> dict[str, Any]:
        payload = _json_after(prompt)
        classes = [need["source_class"] for need in payload["required_source_classes"]]
        if self.events["planned round"] > self.official_rounds:
            classes = []
        claims = []
        for item in payload["coverage_items"]:
            answer = self.answers.get(item.get("text", ""), "")
            passage = next(
                (
                    value["passage_id"]
                    for value in payload["passages"]
                    if answer and answer in value["text"]
                ),
                None,
            )
            claims.append(
                {
                    "coverage_item_id": item["coverage_item_id"],
                    "answered": passage is not None,
                    "source_passage_id": passage,
                    "gap": "" if passage else "no page states it",
                    "statement": answer if passage else "",
                    "authority_class": (classes or ["unclassified"])[0],
                    "freshness_status": "not_applicable",
                }
            )
        return {"claims": claims}

    @staticmethod
    def _report(name: str, schema: dict[str, Any], sections: str, **section: Any):
        return {
            "schema_version": name,
            "run_id": schema["run_id"]["enum"][0],
            "evidence_packet_revision": schema["evidence_packet_revision"]["enum"][0],
            sections: [{"section_id": "findings", "title": "Findings", **section}],
            "unsupported_claims": [],
        }

    def _outline(self, prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        packet = _json_after(prompt)
        cited = {b["claim_id"]: b["passage_ids"] for b in packet["bindings"]}
        claims = [
            {
                "claim_id": claim["claim_id"],
                "statement": claim["statement"],
                "section_role": "primary",
                "required_passage_ids": cited[claim["claim_id"]],
            }
            for claim in packet["claims"]
        ]
        return self._report(
            "synthesis-outline-v1", schema, "outline_sections", claims=claims
        )

    def _draft(self, _prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        section = schema["report_sections"]["items"]["properties"]
        references = [
            {
                "claim_id": choice["properties"]["claim_id"]["const"],
                "passage_ids": choice["properties"]["passage_ids"]["items"]["enum"],
                "relationship": choice["properties"]["relationship"]["const"],
            }
            for choice in section["claim_references"]["items"]["oneOf"]
        ]
        body = " ".join(self.answers.values())
        report = self._report(
            "synthesis-draft-v1",
            schema,
            "report_sections",
            body=body,
            claim_references=references,
        )
        return {**report, "limitations": []}

    def _citations(self, _prompt: str, schema: dict[str, Any]) -> dict[str, Any]:
        count = schema["validation_results"]["minItems"]
        rejected = self.events["citations"] <= self.rejected_drafts
        verdict = (
            {"status": "unsupported", "issue": "The page does not say this."}
            if rejected
            else {"status": "valid", "issue": ""}
        )
        return {"validation_results": [verdict] * count}

    def _bindings(self, prompt: str) -> dict[str, Any]:
        payload = _json_after(prompt)
        return {
            "evaluations": [
                {
                    "claim_id": claim["claim_id"],
                    "semantic_status": "supported",
                    "bindings": [
                        {
                            "passage_ids": [passage],
                            "relationship": "supports",
                            "confidence": 0.9,
                            "uncertainty": "",
                        }
                        for passage in claim["required_passage_ids"]
                    ],
                }
                for claim in payload["claims"]
            ]
        }


FILLER = "\n\n".join(
    f"Section {number} describes the installation, layout and maintenance of the "
    "product in general terms, without giving any particular setting."
    for number in range(1, 7)
)


def _serve(world: World) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _reply(self, value: Any, status: int = 200) -> None:
            data = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            self._reply({"data": [{"id": "scripted", "max_model_len": 32768}]})

        def do_POST(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            try:
                if self.path == "/firecrawl":
                    self._reply(world.firecrawl(body))
                elif self.path.endswith("/embeddings"):
                    world.seen("embedding")
                    texts = body["input"]
                    count = 1 if isinstance(texts, str) else len(texts)
                    vector = [1.0, 0.0, 0.0, 0.0]
                    self._reply({"data": [{"embedding": vector}] * count})
                else:
                    content = json.dumps(world.model(body))
                    message = {"content": content}
                    self._reply(
                        {"choices": [{"message": message, "finish_reason": "stop"}]}
                    )
            except (BrokenPipeError, ConnectionResetError):
                pass  # The run was killed while waiting.
            except Exception as exc:
                self._reply({"error": repr(exc)}, 500)
                raise

        def log_message(self, *_args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class Lab:
    """One isolated copy of the skill: databases, files and outside services."""

    def __init__(self, tmp_path: Path, world: World, template: str):
        self.world = world
        self.server = _serve(world)
        url = f"http://127.0.0.1:{self.server.server_port}"
        name = f"whole_{uuid4().hex[:12]}"
        base = TEST_DSN.rsplit("/", 1)[0]
        with connect(TEST_DSN) as connection:
            connection.autocommit = True
            connection.execute(f'CREATE DATABASE "{name}" TEMPLATE "{template}"')
        self.dsn = f"{base}/{name}"
        tools = tmp_path / "bin"
        tools.mkdir()
        fake = tools / "firecrawl"
        fake.write_text(FAKE_FIRECRAWL.format(python=sys.executable, url=url))
        fake.chmod(0o755)
        blobs = tmp_path / "blobs"
        blobs.mkdir()
        # Built from nothing, so no live address or key can reach a run.
        self.env = {
            "PATH": f"{tools}:{Path(sys.executable).parent}:/usr/bin:/bin",
            "HOME": str(tmp_path),
            "FIRECRAWL_RESEARCH_AUTO_ENV": "0",
            "DATABASE_URL": self.dsn,
            "BLOB_ROOT": str(blobs),
            "QDRANT_URL": os.environ["QDRANT_URL"],
            "QDRANT_API_KEY": os.environ.get("QDRANT_API_KEY", ""),
            "QDRANT_ALIAS": f"{name}_active",
            "VALKEY_URL": os.environ["VALKEY_URL"],
            "EMBEDDING_URL": f"{url}/v1/embeddings",
            "EMBEDDING_MODEL": name,
            "EMBEDDING_REVISION": "test",
            "EMBEDDING_DIMENSION": "4",
            "GENERATIVE_URL": f"{url}/v1",
            "GENERATIVE_MODEL": "scripted",
        }
        built = subprocess.run(
            [
                str(REPO / "scripts/research-db"),
                "index-build",
                "--current-config",
                "--all",
            ],
            env=self.env,
            cwd=REPO,
            check=False,
            capture_output=True,
            text=True,
            timeout=RUN_SECONDS,
        )
        assert built.returncode == 0, built.stdout + built.stderr

    def start(
        self, *args: str, script: str = "fresearch", **env: str
    ) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [str(REPO / "scripts" / script), *args],
            env={**self.env, **env},
            cwd=REPO,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )

    @staticmethod
    def finish(process: subprocess.Popen[str]) -> dict[str, Any]:
        out, err = process.communicate(timeout=RUN_SECONDS)
        try:
            result = json.loads(out)
        except json.JSONDecodeError:
            pytest.fail(
                f"no result was printed; exit {process.returncode}: {err[-600:]}"
            )
        return {**result, "exit": process.returncode, "stderr": err}

    def run(self, *args: str, **env: str) -> dict[str, Any]:
        return self.finish(self.start(*args, **env))

    def kill(self, process: subprocess.Popen[str]) -> str:
        """Kill the run at the point it is held, and return its public ID."""
        assert self.world.wait_until_stopped(), "the run never reached that point"
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        self.world.release()
        return self.run_id()

    def run_id(self) -> str:
        rows = self.sql("SELECT external_run_id FROM research_runs")
        return rows[0][0] if rows else ""

    def kill_before_write(
        self,
        process_args: list[str],
        table: str,
        when: str = "true",
        write: str = "INSERT",
    ) -> str:
        """Kill a run as it writes the first matching row, before it commits."""
        with connect(self.dsn) as control:
            control.autocommit = True
            control.execute("SELECT pg_advisory_lock(1)")
            control.execute(
                "CREATE OR REPLACE FUNCTION hold() RETURNS trigger LANGUAGE plpgsql AS "
                "$$BEGIN PERFORM pg_advisory_xact_lock(1); RETURN NEW; END$$"
            )
            control.execute(
                f"CREATE TRIGGER hold BEFORE {write} ON {table} FOR EACH ROW "
                f"WHEN ({when}) EXECUTE FUNCTION hold()"
            )
            process = self.start(*process_args)
            waiting = "SELECT pid FROM pg_locks WHERE locktype='advisory' AND NOT granted AND objid=1"
            deadline = time.monotonic() + REACH_SECONDS
            while not (held := control.execute(waiting).fetchall()):
                assert process.poll() is None, process.communicate()
                assert time.monotonic() < deadline, "the run never wrote that row"
                time.sleep(0.02)
            os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            for (pid,) in held:
                control.execute("SELECT pg_terminate_backend(%s)", (pid,))
            control.execute(f"DROP TRIGGER hold ON {table}")
        return self.run_id()

    def sql(self, query: str) -> list[tuple[Any, ...]]:
        with connect(self.dsn) as connection:
            return connection.execute(query).fetchall()


@pytest.fixture(scope="module")
def template() -> str:
    name = f"whole_template_{uuid4().hex[:8]}"
    with connect(TEST_DSN) as connection:
        connection.autocommit = True
        connection.execute(f'CREATE DATABASE "{name}"')
    migrate(f"{TEST_DSN.rsplit('/', 1)[0]}/{name}")
    return name


@pytest.fixture
def lab(tmp_path: Path, template: str) -> Iterator[Callable[[World], Lab]]:
    made: list[Lab] = []

    def make(world: World) -> Lab:
        made.append(Lab(tmp_path, world, template))
        return made[-1]

    yield make
    for item in made:
        item.world.release()
        item.server.shutdown()
        assert not item.sql(
            "SELECT c.stage, r.state FROM semantic_calls c JOIN research_runs r "
            "ON r.id = c.run_id WHERE c.status = 'running' "
            "AND r.state IN ('completed', 'partial', 'failed', 'cancelled')"
        ), "a finished run still has a model call open"


QUESTION = "What is the default port of Zeddb?"
ANSWER = "The default port of Zeddb is 4141."
OTHER = "Zeddb is a small database written for teaching."


def _pages(host: str, *texts: str) -> dict[str, str]:
    return {
        f"https://{host}{n}.example.org/manual/settings": text
        for n, text in enumerate(texts, 1)
    }


def _statements(result: dict[str, Any]) -> list[str]:
    ready = (result.get("handoff") or {}).get("citation_ready") or {}
    return [claim["statement"] for claim in ready.get("claims", [])]


SECOND_QUESTION = "What is the default user of Zeddb?"
SECOND_ANSWER = "The default user of Zeddb is keeper."
BOTH = f"{QUESTION} {SECOND_QUESTION}"


def _two_questions() -> World:
    """Two searches that each find their own two pages."""
    port = _pages("port", ANSWER, OTHER)
    user = _pages("user", SECOND_ANSWER, f"{OTHER} It has one user.")
    return World(
        {QUESTION: ANSWER, SECOND_QUESTION: SECOND_ANSWER},
        [{**port, **user}],
        {**dict.fromkeys(port, "port"), **dict.fromkeys(user, "user")},
    )


def _assert_completed(result: dict[str, Any], world: World, *answers: str) -> None:
    assert result.get("lifecycle_state") == "completed", (
        json.dumps({k: v for k, v in result.items() if k != "handoff"}),
        dict(world.events),
    )
    assert sorted(_statements(result)) == sorted(answers)
    assert result["exit"] == 0


@pytest.mark.parametrize("rounds", [1, 2, 3])
def test_a_run_keeps_searching_until_a_page_answers(lab: Any, rounds: int) -> None:
    found = [_pages(f"round{n}", f"{OTHER} Note {n}.") for n in range(1, rounds)]
    run = lab(World({QUESTION: ANSWER}, [*found, _pages("docs", ANSWER)]))
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
    assert run.world.events["search"] == rounds


@pytest.mark.parametrize(
    ("event", "count"),
    [
        ("intent", 1),
        ("plan", 1),
        ("search", 1),
        ("search", 2),
        ("scrape", 1),
        ("scrape", 2),
        ("scrape", 3),
        ("claims", 1),
        ("bindings", 1),
    ],
)
def test_a_killed_run_can_be_continued(lab: Any, event: str, count: int) -> None:
    world = _two_questions()
    run = lab(world)
    world.stop_at(event, count)
    run_id = run.kill(run.start("run", BOTH))
    _assert_completed(run.run("continue", run_id), world, ANSWER, SECOND_ANSWER)
    # Only a page that was being read when the run died may be read again.
    assert world.events["scrape"] <= len(world.pages) + (event == "scrape")
    assert world.events["search"] <= 2 + (event == "search"), world.events


@pytest.mark.parametrize(
    "state",
    [
        "planning",
        "corpus_review",
        "retrieving",
        "coverage_review",
        "acquiring",
        "extracting",
        "indexing",
        "synthesizing",
        "validating",
        "completed",
    ],
)
def test_a_run_killed_between_stages_can_be_continued(lab: Any, state: str) -> None:
    world = _two_questions()
    run = lab(world)
    when = f"NEW.next_state = '{state}'"
    run_id = run.kill_before_write(["run", BOTH], "research_run_transitions", when)
    _assert_completed(run.run("continue", run_id), world, ANSWER, SECOND_ANSWER)
    assert world.events["scrape"] == len(world.pages)


@pytest.mark.parametrize(
    "table", ["documents", "coverage_events", "research_claims", "claim_evidence_links"]
)
def test_a_run_killed_while_saving_can_be_continued(lab: Any, table: str) -> None:
    world = _two_questions()
    run = lab(world)
    run_id = run.kill_before_write(["run", BOTH], table)
    _assert_completed(run.run("continue", run_id), world, ANSWER, SECOND_ANSWER)
    # Killed at "documents", the run was still saving the page it had just read.
    # That page was not stored, so it alone is read again.
    assert world.events["scrape"] == len(world.pages) + (table == "documents")


@pytest.mark.parametrize(
    ("event", "count"), [("search", 2), ("scrape", 3), ("scrape", 4), ("claims", 2)]
)
def test_a_run_killed_in_its_second_round_can_be_continued(
    lab: Any, event: str, count: int
) -> None:
    first = _pages("first", f"{OTHER} Note 1.", f"{OTHER} Note 2.")
    world = World({QUESTION: ANSWER}, [first, _pages("docs", ANSWER, OTHER)])
    run = lab(world)
    world.stop_at(event, count)
    run_id = run.kill(run.start("run", QUESTION))
    _assert_completed(run.run("continue", run_id), world, ANSWER)
    assert world.events["scrape"] <= len(world.pages) + (event == "scrape")


WITH_REPORT = ["run", "--delivery-mode", "self_synthesized", BOTH]


def _assert_reported(run: Any, result: dict[str, Any]) -> None:
    _assert_completed(result, run.world, ANSWER, SECOND_ANSWER)
    calls = run.sql(
        "SELECT stage, count(*) FROM semantic_calls WHERE status = 'complete' "
        "AND stage IN ('outline', 'draft', 'citation_pass') GROUP BY stage"
    )
    assert len(calls) == 3, calls
    assert not run.sql("SELECT 1 FROM semantic_calls WHERE status = 'running'")


@pytest.mark.parametrize("step", ["outline", "draft", "citations"])
def test_a_run_killed_while_asking_for_its_report_can_be_continued(
    lab: Any, step: str
) -> None:
    run = lab(_two_questions())
    run.world.stop_at(step)
    run_id = run.kill(run.start(*WITH_REPORT))
    _assert_reported(run, run.run("continue", run_id))


@pytest.mark.parametrize("saved", [False, True], ids=["saving", "saved"])
@pytest.mark.parametrize("step", ["outline", "draft", "citation_pass"])
def test_a_run_killed_while_saving_its_report_can_be_continued(
    lab: Any, step: str, saved: bool
) -> None:
    run = lab(_two_questions())
    name = f"synthesis-{step.replace('_', '-')}-v1"
    run_id = (
        run.kill_before_write(
            WITH_REPORT,
            "synthesis_stages",
            f"NEW.stage_name = '{step}' AND NEW.stage_status = 'completed'",
            "UPDATE",
        )
        if saved
        else run.kill_before_write(
            WITH_REPORT, "semantic_artifacts", f"NEW.schema_name = '{name}'"
        )
    )
    _assert_reported(run, run.run("continue", run_id))


@pytest.mark.parametrize("step", ["outline", "draft", "citations"])
def test_a_curated_report_killed_while_being_written_can_be_continued(
    lab: Any, step: str
) -> None:
    run = lab(_two_questions())
    run_id = run.run("run", "--curated", BOTH)["run_id"]

    def frun(command: str, *args: str) -> tuple[int, str]:
        process = run.start(command, run_id, *args, script="frun")
        out, err = process.communicate(timeout=RUN_SECONDS)
        return process.returncode, out + err

    assert frun("seal-acquisition")[0] == 0
    run.world.stop_at(step)
    run.kill(run.start("synthesize", run_id, script="frun"))
    # Another process works on it: the second one is told so and changes nothing.
    run.world.stop_at(step)
    process = run.start("synthesize", run_id, script="frun")
    assert run.world.wait_until_stopped()
    code, said = frun("synthesize")
    assert code != 0
    assert "another process is already working" in said
    run.world.release()
    out, err = process.communicate(timeout=RUN_SECONDS)
    assert process.returncode == 0, out + err
    code, said = frun("finish", "--outcome", "satisfied")
    assert code == 0, said
    assert run.sql("SELECT state FROM research_runs") == [("completed",)]


@pytest.mark.parametrize("step", ["outline", "draft", "citations"])
def test_a_process_that_lost_its_hold_cannot_harm_the_report(
    lab: Any, step: str
) -> None:
    run = lab(_two_questions())
    run.world.stop_at(step)
    first = run.start(*WITH_REPORT)
    assert run.world.wait_until_stopped()
    _drop_hold(run)
    second = run.start("continue", run.run_id())
    # The first process gets its answer while the second is asking the same thing.
    run.world.pause_next(step)
    late = run.finish(first)
    assert run.sql(
        "SELECT count(*) FROM synthesis_stages WHERE stage_status = 'running'"
    ) == [(1,)], late
    run.world.release()
    _assert_reported(run, run.finish(second))
    _assert_told_to_wait(late)


@pytest.mark.parametrize(
    ("step", "later"),
    [
        ("search", "claims"),
        ("scrape", "bindings"),
        ("claims", "draft"),
        ("bindings", "outline"),
        ("bindings", "citations"),
        ("draft", "citations"),
    ],
)
def test_a_process_that_lost_its_hold_changes_nothing(
    lab: Any, step: str, later: str
) -> None:
    run = lab(_two_questions())
    run.world.stop_at(step)
    first = run.start(*WITH_REPORT)
    assert run.world.wait_until_stopped()
    _drop_hold(run)
    second = run.start("continue", run.run_id())

    def contents() -> list[tuple[Any, ...]]:
        tables = run.sql(
            "SELECT table_name FROM information_schema.columns "
            "WHERE column_name = 'run_id' AND table_schema = 'public' ORDER BY 1"
        )
        return [
            (
                name,
                *run.sql(
                    f"SELECT md5(string_agg(t::text, '' ORDER BY t::text)) "
                    f"FROM {name} t"
                )[0],
            )
            for (name,) in tables
        ]

    before = run.world.pause_next(later, contents)
    late = run.finish(first)
    assert contents() == before
    _assert_told_to_wait(late)
    run.world.release()
    _assert_reported(run, run.finish(second))


def test_a_curated_report_stops_when_its_hold_is_lost(lab: Any) -> None:
    run = lab(_two_questions())
    run_id = run.run("run", "--curated", BOTH)["run_id"]
    sealed = run.start("seal-acquisition", run_id, script="frun")
    sealed.communicate(timeout=RUN_SECONDS)
    assert sealed.returncode == 0
    run.world.stop_at("draft")
    process = run.start("synthesize", run_id, script="frun")
    assert run.world.wait_until_stopped()
    _drop_hold(run)
    run.world.release()
    out, err = process.communicate(timeout=RUN_SECONDS)
    assert process.returncode != 0
    assert "no longer holds the research run" in out + err
    assert "Traceback" not in out + err
    assert run.sql("SELECT status FROM semantic_calls WHERE stage = 'draft'") == [
        ("running",)
    ]


@pytest.mark.parametrize("rejected", [1, 5])
def test_a_rejected_draft_stays_rejected_after_a_kill(lab: Any, rejected: int) -> None:
    run = lab(_two_questions())
    run.world.rejected_drafts = rejected
    run_id = run.kill_before_write(
        WITH_REPORT,
        "synthesis_stages",
        f"NEW.stage_name = 'citation_pass' AND NEW.attempts = {rejected + 1}",
        "UPDATE",
    )
    result = run.run("continue", run_id)
    if rejected == 1:
        _assert_reported(run, result)
        assert run.world.events["draft"] == 2
    else:
        assert result["disposition"] == "blocked", result
        assert "rejected 5 drafts" in result["diagnostics"][0]
        assert run.world.events["citations"] == 5


@pytest.mark.parametrize("step", ["plan", "claims", "draft"])
def test_cancelling_a_killed_run_closes_its_model_call(lab: Any, step: str) -> None:
    run = lab(_two_questions())
    run.world.stop_at(step)
    run_id = run.kill(run.start(*WITH_REPORT))
    process = run.start("cancel", run_id, script="frun")
    out, err = process.communicate(timeout=RUN_SECONDS)
    assert process.returncode == 0, out + err
    assert run.sql("SELECT state FROM research_runs") == [("cancelled",)]
    assert run.sql("SELECT status FROM semantic_calls ORDER BY created_at DESC")[0] == (
        "cancelled",
    )


@pytest.mark.parametrize("step", ["outline", "draft", "citations"])
def test_a_late_answer_cannot_undo_a_finished_report(lab: Any, step: str) -> None:
    run = lab(_two_questions())
    run.world.stop_at(step)
    first = run.start(*WITH_REPORT)
    assert run.world.wait_until_stopped()
    _drop_hold(run)
    _assert_reported(run, run.run("continue", run.run_id()))
    query = "SELECT stage_name, stage_status, attempts FROM synthesis_stages ORDER BY 1"
    stages = run.sql(query)
    run.world.release()
    _assert_reported(run, run.finish(first))
    assert run.sql(query) == stages


def test_a_run_killed_again_while_being_continued_can_still_finish(lab: Any) -> None:
    world = _two_questions()
    run = lab(world)
    moved_to = "NEW.next_state = '{}'".format
    transitions = "research_run_transitions"
    run_id = run.kill_before_write(["run", BOTH], transitions, moved_to("extracting"))
    again = ["continue", run_id]
    run.kill_before_write(again, transitions, moved_to("indexing"))
    run.kill_before_write(again, "evidence_packets")
    _assert_completed(run.run(*again), world, ANSWER, SECOND_ANSWER)
    assert world.events["scrape"] == len(world.pages)


def test_a_run_is_never_created_without_its_settings(lab: Any) -> None:
    world = _two_questions()
    run = lab(world)
    settings = "NEW.event_type = 'controller.policy_recorded'"
    assert run.kill_before_write(["run", BOTH], "research_events", settings) == ""
    _assert_completed(run.run("run", BOTH), world, ANSWER, SECOND_ANSWER)


def test_each_planned_search_is_linked_to_what_it_found(lab: Any) -> None:
    run = lab(_two_questions())
    _assert_completed(run.run("run", BOTH), run.world, ANSWER, SECOND_ANSWER)
    linked = run.sql(
        "SELECT q.status,count(r.id) FROM search_plan_queries q "
        "LEFT JOIN search_responses r ON r.plan_query_id=q.id "
        "AND r.plan_id=q.plan_id AND r.run_id=q.run_id GROUP BY q.id,q.status"
    )
    assert linked == [("succeeded", 1), ("succeeded", 1)]


def test_a_run_that_finds_no_answer_does_not_claim_to_be_complete(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("other", OTHER)]))
    result = run.run("run", QUESTION)
    assert result["lifecycle_state"] != "completed"
    assert ANSWER not in _statements(result)


def test_a_source_requirement_is_judged_on_the_final_evidence(lab: Any) -> None:
    world = World(
        {QUESTION: ANSWER, SECOND_QUESTION: SECOND_ANSWER},
        [_pages("docs", ANSWER), _pages("late", SECOND_ANSWER)],
    )
    # The first page counts as an official source, but not in the later rounds.
    world.official_rounds = 1
    run = lab(world)
    result = run.run("run", BOTH)
    assert result["lifecycle_state"] == "partial", result
    assert result["objective_satisfied"] is False
    assert world.events["claims"] > 1
    statuses = run.sql(
        "SELECT new_status FROM coverage_events WHERE new_status IS NOT NULL AND "
        "item_id IN (SELECT item_id FROM coverage_events WHERE event_type = "
        "'item_created' AND item_type = 'source_requirement') ORDER BY coverage_revision"
    )
    assert ("satisfied",) in statuses
    assert statuses[-1] == ("acquired",)


@pytest.mark.parametrize("state", ["extracting", "indexing"])
def test_a_killed_run_with_an_unreadable_page_can_be_continued(
    lab: Any, state: str
) -> None:
    world = _two_questions()
    world.unreadable = {url for url, text in world.pages.items() if text == OTHER}
    run = lab(world)
    when = f"NEW.next_state = '{state}'"
    run_id = run.kill_before_write(["run", BOTH], "research_run_transitions", when)
    _assert_completed(run.run("continue", run_id), world, ANSWER, SECOND_ANSWER)


def _killed_in_search(lab: Any) -> tuple[World, Lab, str]:
    world = _two_questions()
    run = lab(world)
    world.stop_at("search")
    return world, run, run.kill(run.start("run", BOTH))


def _assert_told_to_wait(result: dict[str, Any]) -> None:
    assert result["disposition"] == "continue_automatic", result
    assert result["action_kind"] == "wait", result
    assert "another process is already working" in result["diagnostics"][0]


@pytest.mark.parametrize("event", ["plan", "search", "scrape", "claims"])
def test_a_second_continue_leaves_the_run_to_the_first(lab: Any, event: str) -> None:
    world = _two_questions()
    run = lab(world)
    world.stop_at(event)
    first = run.start("run", BOTH)
    assert world.wait_until_stopped()
    run_id = run.sql("SELECT external_run_id FROM research_runs")[0][0]
    before = dict(world.events)
    _assert_told_to_wait(run.run("status", run_id))
    _assert_told_to_wait(run.run("continue", run_id))
    assert dict(world.events) == before
    world.release()
    _assert_completed(run.finish(first), world, ANSWER, SECOND_ANSWER)


def test_five_continues_at_once_leave_one_good_result(lab: Any) -> None:
    world, run, run_id = _killed_in_search(lab)
    world.stop_at("scrape")
    processes = [run.start("continue", run_id) for _ in range(5)]
    deadline = time.monotonic() + REACH_SECONDS
    while sum(p.poll() is None for p in processes) > 1:
        assert time.monotonic() < deadline, "more than one process kept the run"
        time.sleep(0.05)
    world.release()
    results = [run.finish(p) for p in processes]
    winner = [r for r in results if r["action_kind"] != "wait"]
    assert len(winner) == 1, results
    _assert_completed(winner[0], world, ANSWER, SECOND_ANSWER)


def _drop_hold(run: Lab) -> None:
    dropped = run.sql(
        "SELECT pg_terminate_backend(pid) FROM pg_locks JOIN pg_database d "
        "ON d.oid = database WHERE locktype = 'advisory' AND granted "
        "AND datname = current_database() AND pid IN (SELECT pid FROM "
        "pg_stat_activity WHERE state = 'idle')"
    )
    assert dropped == [(True,)]


@pytest.mark.parametrize("event", ["search", "claims", "bindings"])
def test_a_process_that_lost_its_hold_cannot_finish_the_run(
    lab: Any, event: str
) -> None:
    world = _two_questions()
    run = lab(world)
    world.stop_at(event)
    process = run.start("run", BOTH)
    assert world.wait_until_stopped()
    state = run.sql("SELECT state, lifecycle_revision FROM research_runs")
    _drop_hold(run)
    world.release()
    _assert_told_to_wait(run.finish(process))
    assert run.sql("SELECT state, lifecycle_revision FROM research_runs") == state
    _assert_completed(run.run("continue", run.run_id()), world, ANSWER, SECOND_ANSWER)


@pytest.mark.parametrize(
    ("first_is_at", "second_is_at"),
    [("search", "finished"), ("search", "claims"), ("claims", "finished")],
)
def test_a_process_that_lost_its_hold_cannot_harm_the_run(
    lab: Any, first_is_at: str, second_is_at: str
) -> None:
    world, run, run_id = _killed_in_search(lab)
    world.stop_at(first_is_at)
    first = run.start("continue", run_id)
    assert world.wait_until_stopped()
    _drop_hold(run)
    if second_is_at == "finished":
        second = run.finish(run.start("continue", run_id))
        world.release()
        loser = run.finish(first)
    else:
        process = run.start("continue", run_id)
        world.pause_next(second_is_at)
        loser = run.finish(first)
        _assert_told_to_wait(loser)
        world.release()
        second = run.finish(process)
    assert loser["lifecycle_state"] != "failed", loser
    _assert_completed(second, world, ANSWER, SECOND_ANSWER)


def test_an_outside_change_does_not_fail_the_run(lab: Any) -> None:
    world, run, run_id = _killed_in_search(lab)
    world.stop_at("search")
    process = run.start("continue", run_id)
    assert world.wait_until_stopped()
    with connect(run.dsn) as connection:
        connection.execute(
            "UPDATE research_runs SET lifecycle_revision = lifecycle_revision + 1"
        )
    world.release()
    result = run.finish(process)
    assert result["disposition"] == "blocked", result
    assert "revision" in result["diagnostics"][0], result
    assert run.sql("SELECT state FROM research_runs") != [("failed",)]


@pytest.mark.parametrize("event", ["search", "claims", "bindings"])
def test_a_run_ended_by_someone_else_stays_ended(lab: Any, event: str) -> None:
    world, run, run_id = _killed_in_search(lab)
    world.stop_at(event)
    process = run.start("continue", run_id)
    assert world.wait_until_stopped()
    ended = subprocess.run(
        [str(REPO / "scripts/frun"), "cancel", run_id],
        env=run.env,
        cwd=REPO,
        check=False,
        capture_output=True,
        text=True,
        timeout=RUN_SECONDS,
    )
    assert ended.returncode == 0, ended.stdout + ended.stderr
    world.release()
    result = run.finish(process)
    assert result["lifecycle_state"] == "cancelled", result
    assert run.sql("SELECT state FROM research_runs") == [("cancelled",)]


@pytest.mark.parametrize("bad_plans", [1, 3])
def test_invalid_planner_replies_do_not_end_the_run(lab: Any, bad_plans: int) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)])
    world.bad_plans = bad_plans
    run = lab(world)
    result = run.run("run", QUESTION)
    _assert_completed(result, world, ANSWER)
    # Three unusable replies use up the attempts, and the result says what was done.
    said = any("questions as written" in item for item in result["limitations"])
    assert said == (bad_plans == 3)


def test_a_run_ends_when_no_plan_is_ever_usable(lab: Any) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", OTHER)])
    world.bad_plans = 1000
    result = lab(world).run("run", QUESTION)
    assert result["lifecycle_state"] == "partial", result


def test_a_run_killed_between_unusable_plans_can_be_continued(lab: Any) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)])
    world.bad_plans = 1000
    run = lab(world)
    world.stop_at("plan", 3)
    run_id = run.kill(run.start("run", QUESTION))
    _assert_completed(run.run("continue", run_id), world, ANSWER)


@pytest.mark.parametrize(
    "setting", ["QDRANT_URL", "EMBEDDING_URL", "VALKEY_URL"], ids=str.lower
)
def test_an_answer_does_not_need_the_index_services(lab: Any, setting: str) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)]))
    down = "redis://127.0.0.1:1/0" if setting == "VALKEY_URL" else CLOSED
    result = run.run("run", QUESTION, **{setting: down})
    _assert_completed(result, run.world, ANSWER)


def _assert_paused(result: dict[str, Any], service: str) -> None:
    assert result["exit"] == 75, result
    assert result["disposition"] == "blocked", result
    assert result["action_kind"] == "restore_service", result
    assert not result.get("terminal"), result
    assert service in " ".join(result["diagnostics"]), result


@pytest.mark.parametrize("service", ["Firecrawl", "model", "blob storage"])
def test_an_outage_is_named_and_the_run_can_go_on(lab: Any, service: str) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)]))
    env = {
        "Firecrawl": {},
        "model": {"GENERATIVE_URL": f"{CLOSED}/v1"},
        "blob storage": {"BLOB_ROOT": "/proc/nowhere"},
    }[service]
    if service == "Firecrawl":
        run.world.down = {"search", "scrape"}
    result = run.run("run", QUESTION, **env)
    # Trying again during the outage must not use up any limit.
    for _ in range(4):
        _assert_paused(result, service)
        result = run.run("continue", result["run_id"], **env)
    _assert_paused(result, service)
    run.world.down = set()
    _assert_completed(run.run("continue", result["run_id"]), run.world, ANSWER)


def test_a_postgresql_outage_is_named_by_every_command(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)]))
    down = {"DATABASE_URL": "postgresql://postgres@127.0.0.1:1/none"}
    run_id = f"fr_{uuid4().hex}"
    for args in (("run", QUESTION), ("continue", run_id), ("status", run_id)):
        _assert_paused(run.run(*args, **down), "PostgreSQL")


@pytest.mark.parametrize(
    "step", ["intent", "plan", "labels", "claims", "bindings", "scrape"]
)
def test_a_service_lost_during_a_run_is_named_and_the_run_can_go_on(
    lab: Any, step: str
) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)]))
    run.world.down = {step}
    result = run.run("run", QUESTION)
    for _ in range(4):
        _assert_paused(result, "Firecrawl" if step == "scrape" else "model")
        result = run.run("continue", result["run_id"])
    run.world.down = set()
    _assert_completed(run.run("continue", result["run_id"]), run.world, ANSWER)


@pytest.mark.parametrize("step", ["outline", "draft", "citations"])
def test_a_model_outage_while_writing_the_report_is_named(lab: Any, step: str) -> None:
    run = lab(_two_questions())
    run.world.down = {step}
    result = run.run(*WITH_REPORT)
    for _ in range(4):
        _assert_paused(result, "model")
        result = run.run("continue", result["run_id"])
    run.world.down = set()
    _assert_reported(run, run.run("continue", result["run_id"]))


@pytest.mark.parametrize("step", ["search", "scrape", "claims"])
def test_a_postgresql_outage_during_a_run_is_named(lab: Any, step: str) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)]))
    name = run.dsn.rsplit("/", 1)[1]
    run.world.stop_at(step)
    process = run.start("run", QUESTION)
    assert run.world.wait_until_stopped()
    with connect(TEST_DSN) as control:
        control.autocommit = True
        control.execute(f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS false')
        try:
            control.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = %s",
                (name,),
            )
            run.world.release()
            result = run.finish(process)
        finally:
            control.execute(f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS true')
    _assert_paused(result, "PostgreSQL")
    assert result["run_id"] == run.run_id(), result
    _assert_completed(run.run("continue", result["run_id"]), run.world, ANSWER)


def test_blob_storage_lost_during_a_run_is_named(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)]))
    blobs = Path(run.env["BLOB_ROOT"])
    run.world.stop_at("scrape")
    process = run.start("run", QUESTION)
    assert run.world.wait_until_stopped()
    blobs.chmod(0o500)
    try:
        run.world.release()
        result = run.finish(process)
    finally:
        blobs.chmod(0o700)
    _assert_paused(result, "blob storage")
    _assert_completed(run.run("continue", result["run_id"]), run.world, ANSWER)


def test_a_search_that_failed_is_listed_and_the_run_goes_on(lab: Any) -> None:
    run = lab(_two_questions())
    run.world.failing_search = "port"
    result = run.run(*WITH_REPORT)
    listed = [text for text in result["limitations"] if "could not run" in text]
    assert result["terminal"] and result["exit"] == 0, result
    assert listed and all("port" in text and "500" in text for text in listed), result


def test_a_follow_up_search_that_always_fails_does_not_stop_the_run(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", OTHER)]))
    run.world.failing_search = "round 2"
    result = run.run("run", QUESTION)
    assert result["lifecycle_state"] == "partial" and result["exit"] == 0, result
    assert "round 2" in " ".join(result["limitations"]), result


def test_firecrawl_lost_before_a_follow_up_search_is_named(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("a", OTHER), _pages("b", ANSWER)]))
    run.world.stop_at("plan", 2)
    process = run.start("run", QUESTION)
    assert run.world.wait_until_stopped()
    run.world.down = {"search"}
    run.world.release()
    result = run.finish(process)
    _assert_paused(result, "Firecrawl")
    run.world.down = set()
    _assert_completed(run.run("continue", result["run_id"]), run.world, ANSWER)


def test_finding_nothing_is_not_an_outage(lab: Any) -> None:
    result = lab(World({QUESTION: ANSWER}, [{}])).run("run", QUESTION)
    assert result["lifecycle_state"] == "partial" and result["exit"] == 0, result
    assert "could not" not in " ".join(result["limitations"]), result
