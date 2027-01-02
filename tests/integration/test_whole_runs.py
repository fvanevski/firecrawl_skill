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
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import pytest

from firecrawl_skill.research_store.config import StoreConfig
from firecrawl_skill.research_store.index_admin import index_build
from firecrawl_skill.research_store.postgres import connect, migrate
from firecrawl_skill.research_store.store_admin import blob_health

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
        self.prompts: list[tuple[str, str]] = []
        self.bad_plans = 0
        self.secondary_pages: set[str] = set()
        self.unowned_questions: set[str] = set()
        self.official_rounds = 99
        self.official_publications: list[str] | None = None
        self.entities: list[str] = []
        self.down: set[str] = set()
        self.no_reply: set[str] = set()
        self.nonsense: set[str] = set()
        self.refusals: list[tuple[int, str]] = []
        self.hanging: set[str] = set()
        self.slow: set[str] = set()
        self.at_once = self.most_at_once = 0
        self.reads: Counter[str] = Counter()
        self.outage = "connect ECONNREFUSED 127.0.0.1:3002"
        self.failing_search = ""
        self.unreadable: set[str] = set()
        self.refusing: set[str] = set()
        self.http_statuses: dict[str, int] = {}
        self.challenged: set[str] = set()
        self.verdict = ("supported", "supports")
        self.extra_citations: list[str] = []
        self.beside_the_question = False
        self.last_disagrees = False
        self.disputing = ""
        self.outdated = False
        self.changing_questions: set[str] = set()
        self.answer_dates: dict[str, str] = {}
        self.invented = ""
        self.no_answers: set[str] = set()
        self.corrected: Any = lambda answer: answer
        self.other_browser_says: Any = None
        self.unchecked_citations = 0
        self.temporal: dict[str, Any] = {}
        self.ambiguities: list[str] = []
        self.named_pages: list[str] = []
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
        if argv[0] in self.hanging or argv[1] in self.slow:
            with self._lock:
                self.at_once += 1
                self.most_at_once = max(self.most_at_once, self.at_once)
            time.sleep(3)
            with self._lock:
                self.at_once -= 1
        if argv[0] in self.down:
            self.events[f"refused {argv[0]}"] += 1
            return {"error": f"Error: {self.outage}"}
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
        if argv[0] == "parse":
            html = Path(argv[1]).read_text()
            return {"markdown": html, "metadata": {"url": "https://parser.test/x"}}
        url = argv[1]
        self.seen("scrape")
        self.events[f"scrape {url}"] += 1
        self.reads[url] += 1
        if url in self.no_reply:
            return {"error": "Error: Request failed with status code 502"}
        if url in self.unreadable:
            return {"error": "Error: the page could not be read"}
        if url in self.http_statuses:
            status = self.http_statuses[url]
            return {"markdown": f"HTTP {status}", "metadata": {"statusCode": status}}
        if url in self.refusing:
            return {"markdown": "Forbidden", "metadata": {"statusCode": 403}}
        return {
            "markdown": f"# Reference manual\n\n{self.pages[url]}\n\n" + FILLER,
            "metadata": {
                "sourceURL": url,
                "url": url,
                "statusCode": 200,
                "contentType": "text/html",
            },
        }

    def other_browser(self, body: dict[str, Any]) -> dict[str, Any]:
        """The service that reads pages which refuse Firecrawl."""
        url = body["url"]
        self.events[f"other browser {url}"] += 1
        self.seen("other browser")
        text = f"# Reference manual\n\n{self.pages[url]}\n\n{FILLER}\n\n{FILLER}"
        if url in self.challenged:
            text = "Checking your browser before you can continue"
        solution = {"status": 200, "url": url, "response": text}
        return {"status": "ok", "solution": solution | (self.other_browser_says or {})}

    def model(self, body: dict[str, Any]) -> dict[str, Any]:
        schema = body["response_format"]["json_schema"]["schema"]["properties"]
        if "evaluations" in schema:
            evaluation = next(iter(schema["evaluations"]["properties"].values()))
            self.check_sources = "owner" in evaluation["properties"]
        # Some model servers refuse a request with this keyword.
        assert '"format":' not in json.dumps(schema)
        prompt = body["messages"][-1]["content"]
        self.prompts.append((body["messages"][0]["content"], prompt))
        for field, step in (
            ("research_questions", self._intent),
            ("queries", self._plan),
            ("labels", self._labels),
            ("selections", self._selections),
            ("claims", self._claims),
            ("evaluations", self._bindings),
            ("corrections", self._corrections),
        ):
            if field in schema:
                self.seen(step.__name__.strip("_"))
                if step.__name__.strip("_") in self.nonsense:
                    return {field: "nonsense"}
                return step(prompt)
        raise AssertionError(f"unexpected model step: {sorted(schema)}")

    def _intent(self, _prompt: str) -> dict[str, Any]:
        return {
            "schema_version": "smart-objective-intent-v3",
            "objective": "__BOUND_BY_CONTROLLER__",
            "research_questions": list(self.answers),
            "entities": self.entities,
            "jurisdictions": [],
            "user_constraints": [],
            "exact_source_requirements": [
                {"canonical_url": url} for url in self.named_pages
            ],
            "temporal": {
                "kind": "none",
                "start": None,
                "end": None,
                "last_quantity": None,
                "last_unit": None,
                **self.temporal,
            },
            "assumptions": [],
            "ambiguities": self.ambiguities,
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

    def _selections(self, prompt: str) -> dict[str, Any]:
        """Choose the passage of each named page that answers each question."""
        payload = _json_after(prompt)
        chosen = []
        for item in payload["coverage_items"]:
            answer = self.answers.get(item["text"], "")
            for need in payload["exact_source_requirements"]:
                usable = [
                    value["passage_id"]
                    for value in need["passages"]
                    if answer and answer in value["text"]
                ]
                chosen.append(
                    {
                        "coverage_item_id": item["coverage_item_id"],
                        "requirement_id": need["requirement_id"],
                        "source_passage_id": usable[0] if usable else None,
                        "evidence_usable": bool(usable),
                        "rationale": "It states the answer." if usable else "None.",
                    }
                )
        return {"selections": chosen}

    def _claims(self, prompt: str) -> dict[str, Any]:
        payload = _json_after(prompt)
        classes = [need["source_class"] for need in payload["required_source_classes"]]
        claims = []
        for item in payload["coverage_items"]:
            answer = self.answers.get(item.get("text", ""), "")
            cited = [
                value["passage_id"]
                for value in payload["passages"]
                if answer and answer in value["text"]
            ][:4]
            claims.append(
                {
                    "coverage_item_id": item["coverage_item_id"],
                    "answered": bool(cited),
                    "source_passage_ids": cited + self.extra_citations * bool(cited),
                    "gap": "" if cited else "no page states it",
                    "statement": f"{answer}{self.invented}" if cited else "",
                    "authority_class": (classes or ["unclassified"])[0],
                    "freshness_status": "not_applicable",
                }
            )
        return {"claims": claims}

    def _corrections(self, prompt: str) -> dict[str, Any]:
        return {
            "corrections": [
                {
                    "claim_id": claim["claim_id"],
                    "answer": self.corrected(claim["answer"]),
                }
                for claim in _json_after(prompt)["claims"]
            ]
        }

    def _bindings(self, prompt: str) -> dict[str, Any]:
        payload = _json_after(prompt)
        skipped = self.unchecked_citations
        self.unchecked_citations = 0
        return {
            "evaluations": {
                claim["claim_id"]: {
                    **(
                        {
                            "owner": (
                                ""
                                if claim["question"] in self.unowned_questions
                                else "Zeddb"
                            ),
                            "publications": self.official_publications
                            if self.official_publications is not None
                            else (
                                []
                                if claim["question"] in self.unowned_questions
                                else list(
                                    dict.fromkeys(
                                        p["address"]
                                        for p in sorted(
                                            payload["passages"],
                                            key=lambda p: (
                                                p["passage_id"]
                                                not in claim["required_passage_ids"]
                                            ),
                                        )
                                    )
                                )[:6]
                                if self.events["planned round"] <= self.official_rounds
                                else ["https://zeddb.example"]
                            ),
                        }
                        if self.check_sources
                        else {}
                    ),
                    "unstated": (
                        unstated := "the date"
                        if self.beside_the_question
                        else self.invented * (self.invented in claim["statement"])
                    ),
                    "all_stated": not unstated,
                    "outdated": self.outdated,
                    "answers_question": not self.beside_the_question
                    and claim["statement"] not in self.no_answers,
                    "semantic_status": self.verdict[0],
                    "bindings": {
                        passage: {
                            "relationship": (
                                "contradicts"
                                if self.last_disagrees and number
                                else self.verdict[1]
                            ),
                            "confidence": 0.9,
                            "uncertainty": "",
                        }
                        for number, passage in enumerate(
                            claim["required_passage_ids"][skipped:]
                        )
                    },
                    "changes": claim["question"] in self.changing_questions,
                    "statements": {
                        passage["passage_id"]: {
                            **(
                                {
                                    "issued": passage["address"]
                                    not in self.secondary_pages
                                }
                                if self.check_sources
                                else {}
                            ),
                            "says": (
                                self.disputing
                                if self.disputing
                                and self.disputing in passage["text"]
                                and claim["statement"] == ANSWER
                                else (
                                    claim["statement"][:100]
                                    if passage["passage_id"]
                                    in claim["required_passage_ids"]
                                    or claim["statement"] in passage["text"]
                                    else ""
                                )
                            ),
                            "as_of": self.answer_dates.get(passage["address"], ""),
                            "compared": (
                                "different"
                                if self.disputing
                                and self.disputing in passage["text"]
                                and claim["statement"] == ANSWER
                                else (
                                    "same"
                                    if passage["passage_id"]
                                    in claim["required_passage_ids"]
                                    or claim["statement"] in passage["text"]
                                    else "nothing"
                                )
                            ),
                        }
                        for passage in payload["passages"]
                    },
                }
                for claim in payload["claims"]
            }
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
                elif self.path == "/browser":
                    self._reply(world.other_browser(body))
                elif self.path.endswith("/embeddings"):
                    world.seen("embedding")
                    texts = body["input"]
                    count = 1 if isinstance(texts, str) else len(texts)
                    vector = [1.0, 0.0, 0.0, 0.0]
                    self._reply({"data": [{"embedding": vector}] * count})
                else:
                    if world.refusals:
                        code, said = world.refusals.pop(0)
                        system, user = (item["content"] for item in body["messages"])
                        world.prompts.append((system, user))
                        self._reply({"error": said}, code)
                        return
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
        self.other_browser = {"PAGE_FALLBACK_URL": f"{url}/browser"}
        name = f"whole_{uuid4().hex[:12]}"
        self.db_name = name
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
            "EMBEDDING_URL": f"{url}/v1/embeddings",
            "EMBEDDING_MODEL": name,
            "EMBEDDING_REVISION": "test",
            "EMBEDDING_DIMENSION": "4",
            "GENERATIVE_URL": f"{url}/v1",
            "GENERATIVE_MODEL": "scripted",
        }
        index_config = replace(
            StoreConfig.from_env(),
            database_url=self.dsn,
            blob_root=blobs,
            qdrant_url=self.env["QDRANT_URL"],
            qdrant_api_key=self.env["QDRANT_API_KEY"],
            qdrant_alias=self.env["QDRANT_ALIAS"],
            embedding_model=name,
            embedding_url=self.env["EMBEDDING_URL"],
            embedding_revision="test",
            embedding_dimension=4,
            generative_url=self.env["GENERATIVE_URL"],
            generative_model="scripted",
        )
        index_build(index_config)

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

    def run(self, *args: str, script: str = "fresearch", **env: str) -> dict[str, Any]:
        return self.finish(self.start(*args, script=script, **env))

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


def _stored_files(run: Lab) -> dict[str, Any]:
    config = SimpleNamespace(blob_root=Path(run.env["BLOB_ROOT"]))
    return blob_health(config, database_fn=lambda _config: connect(run.dsn))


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
        unreferenced = _stored_files(item)["unreferenced_inventory"]
        assert unreferenced == [], "a stored file belongs to nothing"
        with connect(TEST_DSN) as connection:
            connection.autocommit = True
            connection.execute(f'DROP DATABASE IF EXISTS "{item.db_name}" WITH (FORCE)')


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
    # Only pages that were being read when the run died may be read again.
    assert max(world.reads.values()) <= 1 + (event == "scrape")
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
    # Killed at "documents", the run was still saving the first page it had read.
    # Neither that page nor the others being read were stored.
    again = {url for url, times in world.reads.items() if times > 1}
    assert bool(again) == (table == "documents")
    assert max(world.reads.values()) <= 2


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
    kept = {url for (url,) in run.sql("SELECT canonical_url FROM sources")}
    _assert_completed(run.run("continue", run_id), world, ANSWER)
    assert all(world.reads[url] == 1 for url in kept), (kept, world.reads)
    if event == "scrape":
        assert set(first) <= kept


def _frun(run: Lab, command: str, *args: str, **env: str) -> tuple[int, str]:
    process = run.start(command, *args, script="frun", **env)
    out, err = process.communicate(timeout=RUN_SECONDS)
    return process.returncode, out + err


def _curated(lab: Any, world: World) -> tuple[Lab, str]:
    run = lab(world)
    run_id = run.run("run", "--curated", BOTH)["run_id"]
    code, said = _frun(run, "seal-acquisition", run_id)
    assert code == 0, said
    return run, run_id


def test_curated_runs_of_the_same_chosen_page_answer_their_objective(lab: Any) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER)])
    run = lab(world)
    (page,) = world.pages
    # The second run gets a page that the store already has from the first.
    for _ in range(2):
        code, said = _frun(run, "start", QUESTION, "--run-mode", "curated")
        assert code == 0, said
        run_id = said.split()[0]
        assert _frun(run, "prepare", run_id)[0] == 0
        scrape = run.start(page, "--research-run-id", run_id, script="fscrape")
        out, err = scrape.communicate(timeout=RUN_SECONDS)
        assert scrape.returncode == 0, out + err
        assert _frun(run, "seal-acquisition", run_id)[0] == 0
        code, said = _frun(run, "finish", run_id, "--outcome", "satisfied")
        assert code == 0, said
        _assert_completed(run.run("result", run_id), world, ANSWER)


@pytest.mark.parametrize("step", ["claims", "bindings"])
def test_a_curated_finish_that_was_killed_can_be_repeated(lab: Any, step: str) -> None:
    run, run_id = _curated(lab, _two_questions())
    finish = ("finish", run_id, "--outcome", "satisfied")
    run.world.stop_at(step)
    run.kill(run.start(*finish, script="frun"))
    # Another process works on it: the second one is told so and changes nothing.
    run.world.stop_at(step)
    process = run.start(*finish, script="frun")
    assert run.world.wait_until_stopped()
    code, said = _frun(run, *finish)
    assert code != 0
    assert "another process is already working" in said
    run.world.release()
    out, err = process.communicate(timeout=RUN_SECONDS)
    assert process.returncode == 0, out + err
    _assert_completed(run.run("result", run_id), run.world, ANSWER, SECOND_ANSWER)


@pytest.mark.parametrize(
    ("step", "later"),
    [
        ("search", "claims"),
        ("scrape", "bindings"),
        ("claims", "claims"),
        ("claims", "bindings"),
        ("bindings", "bindings"),
    ],
)
def test_a_process_that_lost_its_hold_changes_nothing(
    lab: Any, step: str, later: str
) -> None:
    run = lab(_two_questions())
    run.world.stop_at(step)
    first = run.start("run", BOTH)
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
    _assert_completed(run.finish(second), run.world, ANSWER, SECOND_ANSWER)


def test_a_curated_finish_stops_when_its_hold_is_lost(lab: Any) -> None:
    run, run_id = _curated(lab, _two_questions())
    run.world.stop_at("claims")
    process = run.start("finish", run_id, "--outcome", "satisfied", script="frun")
    assert run.world.wait_until_stopped()
    _drop_hold(run)
    run.world.release()
    out, err = process.communicate(timeout=RUN_SECONDS)
    assert process.returncode != 0
    assert "no longer holds the research run" in out + err
    assert "Traceback" not in out + err
    assert run.sql("SELECT state FROM research_runs") == [("coverage_review",)]
    assert run.sql("SELECT status FROM semantic_calls ORDER BY created_at DESC")[0] == (
        "running",
    )


@pytest.mark.parametrize("step", ["plan", "claims", "bindings"])
def test_cancelling_a_killed_run_closes_its_model_call(lab: Any, step: str) -> None:
    run = lab(_two_questions())
    run.world.stop_at(step)
    run_id = run.kill(run.start("run", BOTH))
    process = run.start("cancel", run_id, script="frun")
    out, err = process.communicate(timeout=RUN_SECONDS)
    assert process.returncode == 0, out + err
    assert run.sql("SELECT state FROM research_runs") == [("cancelled",)]
    assert run.sql("SELECT status FROM semantic_calls ORDER BY created_at DESC")[0] == (
        "cancelled",
    )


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


def _open_questions(result: dict[str, Any]) -> dict[str, str]:
    return {
        item["text"]: item["remaining_gap"]
        for item in result["handoff"]["unresolved_items"]
        if item["item_type"] == "question"
    }


@pytest.mark.parametrize(
    ("case", "gap"),
    [
        ("nothing found", "no page was checked for this"),
        ("no page readable", "no page was checked for this"),
        ("nothing kept from earlier runs", "no page was checked for this"),
        ("no page answers", "no page states it"),
    ],
)
def test_a_run_without_an_answer_says_what_is_missing(
    lab: Any, case: str, gap: str
) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", OTHER)])
    if case == "nothing found":
        world.rounds = [{}]
    elif case == "no page readable":
        world.unreadable = set(world.pages)
    options = ["--retained-only"] if case == "nothing kept from earlier runs" else []
    run = lab(world)
    result = run.run("run", *options, QUESTION)
    assert result["lifecycle_state"] == "partial", result
    assert result["handoff_ready"] and not result["objective_satisfied"], result
    assert _statements(result) == []
    assert _open_questions(result) == {QUESTION: gap}
    # Asking again gives the same answer and changes nothing.
    events = run.sql("SELECT count(*) FROM coverage_events")
    assert run.run("result", run.run_id()) == result
    assert run.sql("SELECT count(*) FROM coverage_events") == events


def _half_answered() -> World:
    return World(
        {QUESTION: ANSWER, SECOND_QUESTION: SECOND_ANSWER}, [_pages("port", ANSWER)]
    )


def test_a_half_answered_run_returns_the_answer_and_the_open_question(lab: Any) -> None:
    world = _half_answered()
    result = lab(world).run("run", BOTH)
    assert result["lifecycle_state"] == "partial", result
    assert _open_questions(result) == {SECOND_QUESTION: "no page states it"}
    assert _statements(result) == [ANSWER]
    ready = result["handoff"]["citation_ready"]
    assert ready["claims"][0]["uncertainty"] == ""
    cited = ready["bindings"][0]["passage_refs"][0]
    source = next(p for p in ready["passages"] if p["passage_ref"] == cited)
    assert ANSWER in source["text"]
    assert source["source_url"] in world.pages


def test_each_of_many_questions_is_searched_for(lab: Any) -> None:
    things = ("port", "user", "shell", "region", "colour", "page size")
    answers = {
        f"What is the default {thing} of Zeddb?": f"The default {thing} is Z{number}."
        for number, thing in enumerate(things)
    }
    pages = {
        thing: _pages(thing.replace(" ", ""), *([answer] * 4))
        for thing, answer in zip(things, answers.values())
    }
    world = World(
        answers,
        [{url: text for found in pages.values() for url, text in found.items()}],
        only_for={url: thing for thing, found in pages.items() for url in found},
    )
    result = lab(world).run("run", " ".join(answers))
    _assert_completed(result, world, *answers.values())


def test_a_curated_run_finished_as_partial_returns_what_it_found(lab: Any) -> None:
    run, run_id = _curated(lab, _half_answered())
    code, said = _frun(run, "finish", run_id, "--outcome", "satisfied")
    assert code != 0
    assert "--outcome partial" in said
    code, said = _frun(run, "finish", run_id, "--outcome", "partial")
    assert code == 0, said
    result = run.run("result", run_id)
    assert _statements(result) == [ANSWER]
    assert _open_questions(result) == {SECOND_QUESTION: "no page states it"}


@pytest.mark.parametrize(
    "url",
    ["https://hosting.example/zeddb", "https://github.com/unrelated/zeddb-copy"],
)
def test_secondary_source_keeps_answer_and_leaves_source_gap(
    lab: Any, url: str
) -> None:
    world = World({QUESTION: ANSWER}, [{url: ANSWER}])
    world.official_rounds = 0
    result = lab(world).run("run", QUESTION)
    assert _statements(result) == [ANSWER]
    assert result["objective_satisfied"] is False
    assert "no primary or controlling source" in json.dumps(result["handoff"])


def test_repository_followup_reaches_firecrawl_and_binds_the_official_page(
    lab: Any,
) -> None:
    repository = "github.com/zeddb/zeddb"
    official = f"https://{repository}/releases/tag/v1.0"
    world = World(
        {QUESTION: ANSWER},
        [{"https://review.example/default-port": ANSWER, official: ANSWER}],
    )
    world.official_publications = [f"https://{repository}"]
    world.only_for[official] = f"site:{repository} "
    run = lab(world)

    result = run.run("run", QUESTION)

    _assert_completed(result, world, ANSWER)
    assert world.events[f"scrape {official}"] == 1
    queries = [query for (query,) in run.sql("SELECT query_text FROM search_responses")]
    assert any(query.startswith(f"site:{repository} ") for query in queries)
    assert all("site:github.com " not in query for query in queries)


@pytest.mark.parametrize("late_official_source", [True, False], ids=["late", "early"])
def test_comparison_uses_follow_up_branches_only_for_remaining_gaps(
    lab: Any, late_official_source: bool
) -> None:
    third_question = "What is the default database name for Zeddb?"
    third_answer = "The default database name for Zeddb is sample."
    root = "https://zeddb.example"
    official = f"{root}/databases"
    world = World(
        {
            QUESTION: ANSWER,
            SECOND_QUESTION: SECOND_ANSWER,
            third_question: third_answer,
        },
        [
            {
                f"{root}/ports": ANSWER,
                f"{root}/users": SECOND_ANSWER,
                official: third_answer,
            },
            {"https://guide.example/default-db": third_answer},
        ],
    )
    world.entities = ["Zeddb", "Otherdb"]
    world.official_publications = [root]
    if late_official_source:
        world.only_for[official] = "site:zeddb.example "
    run = lab(world)

    result = run.run("run", "Compare database defaults for Zeddb and Otherdb")

    _assert_completed(result, world, ANSWER, SECOND_ANSWER, third_answer)
    searches = run.sql(
        "SELECT query_text, plan_query_id IS NOT NULL FROM search_responses ORDER BY created_at"
    )
    if late_official_source:
        assert [planned for _, planned in searches] == [True, True, True, False, False]
        assert searches[3][0].endswith("round 2")
        assert searches[4][0].startswith("site:zeddb.example ")
    else:
        assert [planned for _, planned in searches] == [True, True, True]
    assert world.events[f"scrape {official}"] == 1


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
    # Wait for all concurrent scrapes of the first process before snapshotting
    # events, so in-flight sibling scrape threads cannot race the assertion.
    world.stop_at(event, len(world.pages) if event == "scrape" else 1)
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


@pytest.mark.parametrize("setting", ["QDRANT_URL", "EMBEDDING_URL"], ids=str.lower)
def test_an_answer_does_not_need_the_index_services(lab: Any, setting: str) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)]))
    result = run.run("run", QUESTION, **{setting: CLOSED})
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


@pytest.mark.parametrize(
    "error",
    [
        "getaddrinfo ENOTFOUND firecrawl.test",
        "getaddrinfo EAI_AGAIN firecrawl.test",
        "connect ETIMEDOUT 192.0.2.1:3002",
        "Request failed with status code 502",
        "Request failed with status code 401",
        "Request failed with status code 429",
    ],
)
def test_firecrawl_lost_before_a_later_search_does_not_end_the_run(
    lab: Any, error: str
) -> None:
    rounds = [_pages("other", OTHER), _pages("docs", ANSWER)]
    run = lab(World({QUESTION: ANSWER}, rounds))
    run.world.outage = error
    run.world.stop_at("plan", 2)
    process = run.start("run", QUESTION)
    assert run.world.wait_until_stopped()
    run.world.down = {"search"}
    run.world.release()
    result = run.finish(process)
    _assert_paused(result, "Firecrawl")
    run.world.down = set()
    _assert_completed(run.run("continue", result["run_id"]), run.world, ANSWER)


@pytest.mark.parametrize("planned", [1, 2])
def test_a_search_left_hanging_is_run_again(lab: Any, planned: int) -> None:
    rounds = [_pages("other", OTHER), _pages("docs", ANSWER)][-planned:]
    run = lab(World({QUESTION: ANSWER}, rounds))
    env = {"FIRECRAWL_EXTRACTION_CANDIDATE_TIMEOUT_SECONDS": "1"}
    run.world.stop_at("plan", planned)
    process = run.start("run", QUESTION, **env)
    assert run.world.wait_until_stopped()
    run.world.hanging = {"search"}
    run.world.release()
    result = run.finish(process)
    for _ in range(2):
        _assert_paused(result, "Firecrawl")
        result = run.run("continue", result["run_id"], **env)
    _assert_paused(result, "Firecrawl")
    run.world.hanging = set()
    _assert_completed(run.run("continue", result["run_id"]), run.world, ANSWER)


def test_a_result_says_when_no_page_could_be_read(lab: Any) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)])
    world.unreadable = set(world.pages)
    result = lab(world).run("run", QUESTION)
    assert result["disposition"] == "terminal_partial"
    assert any(
        "2 of the 2 pages chosen could not be read" in text
        and "page could not be read" in text
        for text in result["handoff"]["limitations"]
    )


@pytest.mark.parametrize(
    "command",
    [
        ("start", QUESTION, "--run-mode", "curated"),
        ("prepare", "ID"),
        ("assets", "ID"),
        ("seal-acquisition", "ID"),
        ("resume", "ID"),
        ("finish", "ID", "--outcome", "satisfied"),
        ("status", "ID"),
        ("cancel", "ID"),
        ("integrity", "ID"),
    ],
    ids=lambda command: command[0],
)
def test_frun_names_a_postgresql_outage(lab: Any, command: tuple[str, ...]) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run_id = f"fr_{uuid4().hex}"
    process = run.start(
        *(run_id if part == "ID" else part for part in command),
        script="frun",
        DATABASE_URL="postgresql://postgres@127.0.0.1:1/none",
    )
    out, err = process.communicate(timeout=RUN_SECONDS)
    assert process.returncode == 75, out + err
    assert "ERROR: PostgreSQL could not be used" in err and "Traceback" not in err


def test_one_page_without_a_reply_does_not_stop_a_run(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)]))
    run.world.no_reply = {url for url, text in run.world.pages.items() if text == OTHER}
    assert len(run.world.no_reply) == 1
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)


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
    result = run.run("run", BOTH)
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


def _integrity(run: Lab, run_id: str) -> tuple[int, dict[str, Any]]:
    verdict = run.run("integrity", run_id, script="research-db")
    return verdict["exit"], verdict


def _faults(verdict: dict[str, Any]) -> set[str]:
    return {
        name
        for name, domain in verdict["domains"].items()
        if domain["status"] not in {"pass", "pending", "not_applicable"}
    }


@pytest.mark.parametrize(
    "case", ["answered", "half answered", "nothing found", "nothing kept", "curated"]
)
def test_the_integrity_check_passes_every_kind_of_good_run(lab: Any, case: str) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER)])
    if case == "half answered":
        world = _half_answered()
    elif case == "nothing found":
        world.rounds = [{}]
    if case == "curated":
        run, run_id = _curated(lab, _two_questions())
        code, said = _frun(run, "finish", run_id, "--outcome", "satisfied")
        assert code == 0, said
    else:
        run = lab(world)
        options = ["--retained-only"] if case == "nothing kept" else []
        objective = BOTH if case == "half answered" else QUESTION
        run_id = run.run("run", *options, objective)["run_id"]
    code, verdict = _integrity(run, run_id)
    assert not _faults(verdict), verdict
    assert (code, verdict["overall_status"]) == (0, "pass")


def _damage(run: Lab, *statements: str) -> None:
    """Change stored records behind the back of the rules that protect them."""
    with connect(run.dsn) as connection:
        connection.execute("SET session_replication_role=replica")
        for statement in statements:
            assert connection.execute(statement).rowcount > 0, statement


_NEW_CLAIM = "UPDATE research_claims SET statement='Port 1 is used.'"
_NEW_PACKET_CLAIM = (
    "UPDATE evidence_packets SET payload="
    "jsonb_set(payload,'{claims,0,statement}','\"Port 1 is used.\"')"
)


@pytest.mark.parametrize(
    ("damage", "domain"),
    [
        ([_NEW_CLAIM], "completion"),
        ([_NEW_CLAIM, _NEW_PACKET_CLAIM], "completion"),
        (["DELETE FROM claim_evidence_links"], "completion"),
        (["UPDATE research_runs SET answer_sha256=repeat('0',64)"], "completion"),
        (
            ["UPDATE research_runs SET source_manifest_sha256=repeat('0',64)"],
            "completion",
        ),
        (
            [
                "UPDATE run_asset_membership_members SET chunk_ids=ARRAY[gen_random_uuid()]"
            ],
            "completion",
        ),
        (
            [
                "UPDATE research_specs SET payload="
                "jsonb_set(payload,'{questions,0,text}','\"Another question?\"')"
            ],
            "completion",
        ),
        (["DELETE FROM research_specs"], "completion"),
        (["UPDATE chunks SET text='Port 1 is used.'"], "stored_pages"),
        (
            [
                "UPDATE chunks SET text='Port 1 is used.',content_sha256="
                "encode(sha256(convert_to('Port 1 is used.','UTF8')),'hex')"
            ],
            "stored_pages",
        ),
        (["DELETE FROM chunks"], "stored_pages"),
        (["DELETE FROM documents"], "stored_pages"),
        (["DELETE FROM asset_snapshots"], "stored_pages"),
        ([], "stored_pages"),
    ],
    ids=[
        "claim",
        "claim everywhere",
        "link",
        "digest",
        "page list",
        "membership",
        "question",
        "no question",
        "page text",
        "page text and its hash",
        "no page text",
        "no document",
        "no snapshot",
        "page",
    ],
)
def test_the_integrity_check_fails_a_damaged_run(
    lab: Any, damage: list[str], domain: str
) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run_id = run.run("run", QUESTION)["run_id"]
    if damage:
        _damage(run, *damage)
    else:
        ((digest,),) = run.sql("SELECT content_sha256 FROM asset_snapshots")
        (page,) = Path(run.env["BLOB_ROOT"]).rglob(f"*{digest[8:]}*")
        page.chmod(0o600)
        page.write_bytes(b"something else")
    code, verdict = _integrity(run, run_id)
    assert domain in _faults(verdict), verdict
    assert (code, verdict["overall_status"]) == (1, "failure")
    if domain == "completion":
        assert run.run("result", run_id).get("handoff") is None


@pytest.mark.parametrize(
    "damage",
    [
        _NEW_CLAIM,
        _NEW_PACKET_CLAIM.replace("claims,0,statement", "passages,0,text"),
        _NEW_PACKET_CLAIM.replace("claims,0,statement", "passages,0,source_url"),
        "UPDATE evidence_packets SET payload="
        "jsonb_set(payload,'{claim_evidence_bindings}','[]')",
        "UPDATE evidence_packets SET payload=jsonb_set(payload,'{claims}','[]')",
        "DELETE FROM evidence_packets",
        "DELETE FROM claim_evidence_links",
        "UPDATE coverage_snapshots SET ledger=jsonb_set("
        "ledger,'{items,0,status}','\"satisfied\"')",
        "UPDATE run_asset_membership_seals SET membership_sha256=repeat('0',64)",
        "DELETE FROM coverage_events",
        "UPDATE research_specs SET payload="
        "jsonb_set(payload,'{questions,0,text}','\"Another question?\"')",
    ],
    ids=[
        "claim",
        "text",
        "address",
        "bindings",
        "claims",
        "packet",
        "links",
        "coverage",
        "seal",
        "coverage events",
        "question",
    ],
)
def test_the_integrity_check_fails_a_damaged_partial_run(lab: Any, damage: str) -> None:
    run = lab(_half_answered())
    run_id = run.run("run", BOTH)["run_id"]
    assert _integrity(run, run_id)[0] == 0
    _damage(run, damage)
    code, verdict = _integrity(run, run_id)
    assert (code, "completion" in _faults(verdict)) == (1, True), verdict
    result = run.run("result", run_id)
    assert (result.get("handoff"), result["disposition"]) == (None, "blocked")
    assert run.run("status", run_id)["disposition"] == "blocked"


@pytest.mark.parametrize("step", ["claims", "bindings"])
@pytest.mark.parametrize("outcome", ["satisfied", "partial"])
def test_a_model_outage_during_a_curated_finish_loses_nothing(
    lab: Any, step: str, outcome: str
) -> None:
    run, run_id = _curated(
        lab, _two_questions() if outcome == "satisfied" else _half_answered()
    )
    run.world.down = {step}
    code, said = _frun(run, "finish", run_id, "--outcome", outcome)
    assert code == 75, said
    assert "model could not be used" in said and "same command" in said
    assert "Traceback" not in said and "--outcome partial" not in said
    assert run.sql("SELECT state::text FROM research_runs") == [("coverage_review",)]
    run.world.down = set()
    code, said = _frun(run, "finish", run_id, "--outcome", outcome)
    assert code == 0, said
    assert ANSWER in _statements(run.run("result", run_id))


@pytest.mark.parametrize("step", ["claims", "bindings"])
def test_an_unusable_model_answer_does_not_end_a_curated_run(
    lab: Any, step: str
) -> None:
    run, run_id = _curated(lab, _half_answered())
    run.world.nonsense = {step}
    for outcome in ("satisfied", "partial"):
        code, said = _frun(run, "finish", run_id, "--outcome", outcome)
        assert code == 1 and "same command" in said, said
        assert "Traceback" not in said
    assert run.sql("SELECT state::text FROM research_runs") == [("coverage_review",)]
    run.world.nonsense = set()
    code, said = _frun(run, "finish", run_id, "--outcome", "partial")
    assert code == 0, said
    assert ANSWER in _statements(run.run("result", run_id))


def test_a_curated_finish_without_a_model_names_it(lab: Any) -> None:
    run, run_id = _curated(lab, _half_answered())
    finish = ("finish", run_id, "--outcome", "partial")
    code, said = _frun(run, *finish, GENERATIVE_URL=f"{CLOSED}/v1")
    assert code == 75 and "model could not be used" in said, said
    assert _frun(run, *finish)[0] == 0


def test_claims_that_were_never_checked_are_not_returned(lab: Any) -> None:
    run = lab(_half_answered())
    run.world.stop_at("bindings")
    run_id = run.kill(run.start("run", BOTH))
    code, said = _frun(run, "finish", run_id, "--outcome", "partial")
    assert code == 0, said
    held = "SELECT payload->'claims'->0->>'semantic_status' FROM evidence_packets"
    assert run.sql(held) == []
    assert _statements(run.run("result", run_id)) == []


def test_a_request_the_model_refuses_is_not_an_outage(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run.world.stop_at("claims")
    process = run.start("run", QUESTION)
    assert run.world.wait_until_stopped()
    run.world.refusals = [(400, "too long")] * 100
    run.world.release()
    result = run.finish(process)
    assert result.get("action_kind") != "restore_service", result


def test_integrity_names_missing_blob_storage(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run_id = run.run("run", QUESTION)["run_id"]
    code, said = _frun(run, "integrity", run_id, BLOB_ROOT="/proc/nowhere")
    assert code == 75 and "blob storage could not be used" in said, said


def test_an_ended_run_cannot_be_finished_with_another_outcome(lab: Any) -> None:
    run, run_id = _curated(lab, _half_answered())
    assert _frun(run, "finish", run_id, "--outcome", "partial")[0] == 0
    assert _frun(run, "finish", run_id, "--outcome", "partial")[0] == 0
    code, said = _frun(run, "finish", run_id, "--outcome", "satisfied")
    assert code == 1 and "already ended as partial" in said


def test_a_curated_run_without_pages_can_still_get_them(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", OTHER, ANSWER)]))
    code, said = _frun(run, "start", QUESTION, "--run-mode", "curated")
    run_id = said.split()[0]
    assert _frun(run, "prepare", run_id)[0] == 0
    code, said = _frun(run, "seal-acquisition", run_id)
    assert code == 1 and "no page to answer from" in said, said
    pages = list(run.world.pages)
    for number, page in enumerate(pages):
        scrape = run.start(page, "--research-run-id", run_id, script="fscrape")
        out, err = scrape.communicate(timeout=RUN_SECONDS)
        assert scrape.returncode == 0, out + err
        if number:
            break
        ((subject,),) = run.sql("SELECT id::text FROM run_asset_promotion_subjects")
        code, said = _frun(run, "reject", run_id, subject, "--reason", "not useful")
        assert code == 0, said
        code, said = _frun(run, "seal-acquisition", run_id)
        assert code == 1 and "no page to answer from" in said, said
        code, said = _frun(run, "retain", run_id, subject)
        assert code == 1 and "was rejected" in said, said
    code, said = _frun(run, "seal-acquisition", run_id)
    assert code == 0, said


def test_every_prompt_of_a_run_can_be_shown_as_it_was_sent(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    # Removing secrets twice would change the first; the second is one of ours.
    (page,) = run.world.pages
    ours = 'zebra"lamp\\moon'
    run.world.pages[page] += f" Set the cache key: token:v2 here. Ask {ours}."
    run.world.bad_plans = 1
    run.world.refusals = [(500, f"Invalid API key {ours}, key: token:v3 bad")]
    run_id = run.run("run", QUESTION, GENERATIVE_API_KEY=ours)["run_id"]
    shown = run.run("prompts", "--run", run_id, script="finspect")["items"]
    sent = [
        (attempt["system_prompt"], attempt["user_prompt"])
        for call in shown
        for attempt in call["attempts"]
    ]
    assert sorted(sent) == sorted(run.world.prompts)
    assert "key: token:[REDACTED] here" in str(sent)
    assert "Ask [REDACTED]" in str(sent) and "zebra" not in str(sent)
    assert "Invalid API key [REDACTED]" in str(sent)
    assert all(call["matches_recorded_hash"] for call in shown)
    assert any(len(call["attempts"]) == 2 for call in shown), "no retry was shown"
    (claims,) = run.run(
        "prompts", "--run", run_id, "--stage", "claim_extraction", script="finspect"
    )["items"]
    assert ANSWER in json.dumps(claims["answers"])


def test_a_page_that_could_not_be_read_is_named_next_to_the_gap(lab: Any) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)])
    world.unreadable = {url for url, text in world.pages.items() if text == ANSWER}
    result = lab(world).run("run", QUESTION)
    assert _open_questions(result) == {QUESTION: "no page states it"}
    (url,) = world.unreadable
    said = " ".join(result["handoff"]["limitations"])
    assert f"1 of the 2 pages chosen could not be read: {url}" in said, said
    assert "page could not be read" in said


def _refused(world: World) -> str:
    (url,) = world.refusing = {u for u, text in world.pages.items() if text == ANSWER}
    return url


def test_a_page_that_refuses_firecrawl_is_read_another_way(lab: Any) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)])
    url = _refused(world)
    run = lab(world)
    result = run.run("run", QUESTION, **run.other_browser)
    _assert_completed(result, world, ANSWER)
    assert world.events[f"other browser {url}"] == 1
    assert world.events["other browser"] == 1, "a readable page was sent there"
    methods = run.sql(
        "SELECT c.canonical_url, a.method::text, a.exit_status::text "
        "FROM extraction_attempts a JOIN search_candidates c ON c.id = a.candidate_id"
    )
    assert {method for page, method, _ in methods if page == url} == {"browser_capable"}
    assert {method for page, method, _ in methods if page != url} == {
        "firecrawl_main_content"
    }
    stored = run.sql("SELECT canonical_url FROM sources")
    assert (url,) in stored
    code = run.start("integrity", result["run_id"], script="research-db")
    assert code.wait(timeout=RUN_SECONDS) == 0


@pytest.mark.parametrize("problem", ["off", "down", "challenge", "excluded"])
def test_a_page_nobody_can_read_stays_unread(lab: Any, problem: str) -> None:
    pages = {
        "https://docs1.example.org/manual/settings": ANSWER,
        "https://docs2.example.net/manual/settings": OTHER,
    }
    world = World({QUESTION: ANSWER}, [pages])
    url = _refused(world)
    run = lab(world)
    env = {} if problem == "off" else dict(run.other_browser)
    if problem == "down":
        world.down = {"other browser"}
    if problem == "challenge":
        world.challenged = {url}
    if problem == "excluded":
        env["PAGE_FALLBACK_EXCLUDE"] = f"other.test, {urlsplit(url).hostname}"
    result = run.run("run", QUESTION, **env)
    assert result["lifecycle_state"] == "partial", result
    assert _open_questions(result) == {QUESTION: "no page states it"}
    assert f"could not be read: {url} (HTTP status 403" in json.dumps(
        result["handoff"]["limitations"]
    )
    asked = 1 if problem in ("down", "challenge") else 0
    assert world.events[f"other browser {url}"] == asked
    assert (url,) not in run.sql(
        "SELECT s.canonical_url FROM asset_snapshots a JOIN sources s "
        "ON s.id = a.source_id"
    )
    assert world.events["scrape https://docs2.example.net/manual/settings"] == 1


def test_hard_refusal_skips_siblings_without_recording_a_second_http_response(
    lab: Any,
) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)])
    world.refusing = set(world.pages)
    run = lab(world)

    result = run.run("run", QUESTION)

    assert result["lifecycle_state"] == "partial", result
    assert _open_questions(result) == {QUESTION: "no page was checked for this"}
    assert world.events["scrape"] == 1
    assert run.sql(
        "SELECT http_status, backend_status FROM extraction_attempts "
        "ORDER BY http_status NULLS LAST"
    ) == [
        (403, "preflight:response_status:http_error"),
        (None, "preflight:provider_operation:domain_scrape_blocked"),
    ]


@pytest.mark.parametrize(
    "odd",
    [
        {"response": f"<base href='http://[bad'>{ANSWER} {FILLER} {FILLER}"},
        {"url": "http://[bad"},
        {"response": f"\ud800 {ANSWER} {FILLER} {FILLER}"},
    ],
    ids=["base", "address", "half a character"],
)
def test_an_odd_page_from_the_other_browser_does_not_stop_a_run(
    lab: Any, odd: dict[str, Any]
) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)])
    _refused(world)
    world.other_browser_says = odd
    run = lab(world)
    result = run.run("run", QUESTION, **run.other_browser)
    assert result["exit"] == 0, result
    assert result["lifecycle_state"] in {"completed", "partial"}


def test_a_run_killed_while_a_page_is_read_another_way_goes_on(lab: Any) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)])
    _refused(world)
    run = lab(world)
    run.env |= run.other_browser
    world.stop_at("other browser")
    run_id = run.kill(run.start("run", QUESTION))
    _assert_completed(run.run("continue", run_id), world, ANSWER)


def test_unread_pages_are_not_listed_when_nothing_is_missing(lab: Any) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)])
    world.unreadable = {url for url, text in world.pages.items() if text == OTHER}
    result = lab(world).run("run", QUESTION)
    _assert_completed(result, world, ANSWER)
    assert result["handoff"]["limitations"] == []


def test_a_true_statement_beside_the_question_is_no_answer(lab: Any) -> None:
    """Who leads a company now does not say who led it on another date."""
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER)])
    world.beside_the_question = True
    run = lab(world)
    result = run.run("run", QUESTION)
    assert result["lifecycle_state"] == "partial", result
    (gap,) = _open_questions(result).values()
    assert "the date" in gap
    asked = [prompt for _system, prompt in world.prompts if '"statement"' in prompt]
    assert asked and all(QUESTION in prompt for prompt in asked), asked[0][:700]
    code = run.start("integrity", result["run_id"], script="research-db")
    assert code.wait(timeout=RUN_SECONDS) == 0


INVENTED = " It was chosen by Ada on 19 December 2023."


def _without_invention(answer: str) -> str:
    return answer.replace(INVENTED, "")


def _answer_with_invention(lab: Any, corrected: Any) -> tuple[Any, dict[str, Any]]:
    """Ask two questions; the answer to each says more than its page."""
    second = "Who wrote Zeddb?"
    answers = {QUESTION: ANSWER, second: "Zeddb was written by Mo."}
    world = World(answers, [_pages("docs", *answers.values())])
    world.invented = INVENTED
    world.corrected = corrected
    run = lab(world)
    result = run.run("run", f"{QUESTION} {second}")
    code = run.start("integrity", result["run_id"], script="research-db")
    assert code.wait(timeout=RUN_SECONDS) == 0
    return world, result


def test_what_no_source_states_is_taken_out_of_an_answer(lab: Any) -> None:
    world, result = _answer_with_invention(lab, _without_invention)
    _assert_completed(result, world, *world.answers.values())
    claims = result["handoff"]["citation_ready"]["claims"]
    assert {claim["statement"] for claim in claims} == set(world.answers.values())
    assert all("left out" in claim["uncertainty"] for claim in claims)
    assert world.events["corrections"] == 1
    assert world.events["bindings"] == 2


def test_an_answer_that_is_itself_unstated_is_refused(lab: Any) -> None:
    _world, result = _answer_with_invention(
        lab, lambda text: _without_invention(text) if ANSWER in text else ""
    )
    assert result["lifecycle_state"] == "partial", result
    (gap,) = _open_questions(result).values()
    assert "Ada" in gap
    (claim,) = [
        claim
        for claim in result["handoff"]["citation_ready"]["claims"]
        if claim["semantic_status"] == "supported"
    ]
    assert claim["statement"] == ANSWER


def test_a_corrected_answer_is_checked_again(lab: Any) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER)])
    world.invented = INVENTED
    world.corrected = lambda _text: "Zeddb has a port."
    world.no_answers = {"Zeddb has a port."}
    result = lab(world).run("run", QUESTION)
    assert result["lifecycle_state"] == "partial", result
    assert set(_open_questions(result)) == {QUESTION}


def test_a_doubt_that_leads_to_no_correction_is_not_shown(lab: Any) -> None:
    world, result = _answer_with_invention(lab, lambda text: text)
    assert result["lifecycle_state"] == "completed", result
    claims = result["handoff"]["citation_ready"]["claims"]
    assert [claim["uncertainty"] for claim in claims] == ["", ""]
    assert result["handoff"]["limitations"] == []
    assert world.events["bindings"] == 1


def test_the_note_on_a_corrected_answer_names_only_what_was_removed(lab: Any) -> None:
    kept = INVENTED.replace(" on 19 December 2023", "")
    _world, result = _answer_with_invention(
        lab, lambda text: text.replace(INVENTED, kept)
    )
    assert result["lifecycle_state"] == "completed", result
    for claim in result["handoff"]["citation_ready"]["claims"]:
        assert claim["statement"].endswith(kept)
        assert claim["uncertainty"].endswith(": on 19 December 2023.")


def test_a_state_that_has_ended_does_not_answer_a_question_about_now(lab: Any) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER)])
    world.outdated = True
    world.invented = INVENTED
    result = lab(world).run("run", QUESTION)
    assert result["lifecycle_state"] == "partial", result
    (gap,) = _open_questions(result).values()
    assert "has changed by today" in gap
    assert world.events["corrections"] == 0


@pytest.mark.parametrize(
    ("question", "answer"),
    [
        ("Is Node.js 26 LTS?", "Node.js 26 is LTS."),
        ("Zeddb 3.15 came out in?", "Zeddb 3.15.3 came out in May."),
        ("Does Zeddb speak TCP/IP?", "Zeddb speaks tcp/ip only."),
    ],
)
def test_a_saved_page_is_found_by_part_of_a_joined_word(
    lab: Any, question: str, answer: str
) -> None:
    run = lab(World({question: answer}, [_pages("docs", answer, OTHER)]))
    _assert_completed(run.run("run", question), run.world, answer)
    run.world.down.add("search")
    _assert_completed(run.run("run", question), run.world, answer)


def test_a_run_goes_on_after_trouble_with_a_correction(lab: Any) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER)])
    world.invented = INVENTED
    world.corrected = _without_invention
    world.nonsense = {"corrections"}
    run = lab(world)
    result = run.run("run", QUESTION)
    assert result["disposition"] == "blocked", result
    world.nonsense = set()
    world.stop_at("corrections")
    run_id = run.kill(run.start("continue", result["run_id"]))
    _assert_completed(run.run("continue", run_id), world, ANSWER)


def test_a_source_that_disagrees_with_the_answer_is_mentioned(lab: Any) -> None:
    pages = {**_pages("docs", ANSWER), **_pages("notes", f"{ANSWER} Or so.")}
    world = World({QUESTION: ANSWER}, [pages])
    world.last_disagrees = True
    result = lab(world).run("run", QUESTION)
    _assert_completed(result, world, ANSWER)
    (said,) = result["handoff"]["limitations"]
    assert "contradicts" in said and ANSWER in said


OTHER_ANSWER = "The default port of Zeddb is 5252."


def test_an_answer_that_another_page_disputes_is_shown_with_both_pages(
    lab: Any,
) -> None:
    pages = {**_pages("docs", ANSWER), **_pages("notes", OTHER_ANSWER)}
    world = World({QUESTION: ANSWER}, [pages])
    world.disputing = OTHER_ANSWER
    result = lab(world).run("run", QUESTION)
    assert result["lifecycle_state"] == "partial", result
    assert result["objective_satisfied"] is False
    (gap,) = _open_questions(result).values()
    assert OTHER_ANSWER in gap and "https://notes1.example.org" in gap
    assert world.events["planned round"] == 1, "asking again hides a disagreement"

    ready = result["handoff"]["citation_ready"]
    (claim,) = ready["claims"]
    assert (claim["statement"], claim["semantic_status"]) == (ANSWER, "contradicted")
    assert OTHER_ANSWER in claim["uncertainty"]
    host = {
        item["passage_ref"]: item["source_url"].split("/")[2]
        for item in ready["passages"]
    }
    assert {
        host[item["passage_refs"][0]]: item["relationship"]
        for item in ready["bindings"]
    } == {"docs1.example.org": "supports", "notes1.example.org": "contradicts"}


@pytest.mark.parametrize("changes", [True, False])
def test_an_old_source_only_leaves_current_questions_open(
    lab: Any, changes: bool
) -> None:
    question = "How many confirmed moons does Zed have?" if changes else QUESTION
    answer = "Zed has 18 confirmed moons." if changes else ANSWER
    address = "https://official.example.org/facts"
    world = World({question: answer}, [{address: answer}])
    world.answer_dates[address] = "1998"
    if changes:
        world.changing_questions.add(question)
    result = lab(world).run("run", question)
    if changes:
        assert result["lifecycle_state"] == "partial"
        assert _statements(result) == [answer]
        assert "only old evidence" in _open_questions(result)[question]
    else:
        _assert_completed(result, world, answer)
        assert world.events["search"] == 1
        assert "only old evidence" not in json.dumps(result["handoff"])


def test_an_official_answer_keeps_the_conflicting_page_in_the_handoff(lab: Any) -> None:
    manual, message = "https://zeddb.example/docs", "https://zeddb.example/list/42"
    world = World({QUESTION: ANSWER}, [{manual: ANSWER, message: OTHER_ANSWER}])
    world.secondary_pages.add(message)
    world.disputing = OTHER_ANSWER
    result = lab(world).run("run", QUESTION)
    assert result["lifecycle_state"] == "partial", result
    assert result["objective_satisfied"] is False
    ready = result["handoff"]["citation_ready"]
    assert ready["claims"][0]["statement"] == ANSWER
    assert ready["claims"][0]["semantic_status"] == "contradicted"
    urls = {p["passage_ref"]: p["source_url"] for p in ready["passages"]}
    assert {
        urls[b["passage_refs"][0]]: b["relationship"] for b in ready["bindings"]
    } == {manual: "supports", message: "contradicts"}
    assert OTHER_ANSWER in ready["claims"][0]["uncertainty"]


def test_multi_question_run_requires_primary_source_for_every_answer(lab: Any) -> None:
    official_page = "https://zeddb.example/docs"
    blog_page = "https://hosting.example/blog"
    world = World(
        {QUESTION: ANSWER, SECOND_QUESTION: SECOND_ANSWER},
        [{official_page: ANSWER, blog_page: SECOND_ANSWER}],
    )
    world.secondary_pages.add(blog_page)
    result = lab(world).run("run", BOTH)
    assert result["lifecycle_state"] == "partial", result
    assert result["objective_satisfied"] is False
    assert ANSWER in _statements(result)
    assert SECOND_ANSWER in _statements(result)
    unresolved = result["handoff"]["unresolved_items"]
    assert any(
        item["item_type"] == "source_requirement"
        and "not every answer cites" in item["remaining_gap"]
        for item in unresolved
    ), unresolved


def test_only_the_undisputed_question_gets_another_search(lab: Any) -> None:
    disputed = {**_pages("docs", ANSWER), **_pages("notes", OTHER_ANSWER)}
    world = World(
        {QUESTION: ANSWER, SECOND_QUESTION: SECOND_ANSWER},
        [disputed, _pages("late", SECOND_ANSWER)],
    )
    world.disputing = OTHER_ANSWER
    result = lab(world).run("run", BOTH)
    assert result["lifecycle_state"] == "partial", result
    assert world.events["claims"] == 2
    assert SECOND_ANSWER in _statements(result)
    (gap,) = _open_questions(result).values()
    assert OTHER_ANSWER in gap
    # Two searches in the first round, and only one in the second.
    assert world.events["search"] == 3


def test_a_question_that_names_its_page_is_not_disputed_by_other_pages(
    lab: Any,
) -> None:
    pages = {**_pages("docs", ANSWER), **_pages("notes", OTHER_ANSWER)}
    (named, _other) = pages
    world = World({QUESTION: ANSWER}, [pages])
    world.named_pages = [named]
    world.disputing = OTHER_ANSWER
    result = lab(world).run("run", f"{QUESTION} Use {named}")
    _assert_completed(result, world, ANSWER)


@pytest.mark.parametrize("curated", [False, True])
def test_a_contradicted_claim_answers_nothing(lab: Any, curated: bool) -> None:
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER)])
    world.verdict = ("contradicted", "contradicts")
    if curated:
        run, run_id = _curated(lab, world)
        code, said = _frun(run, "finish", run_id, "--outcome", "satisfied")
        assert code != 0 and "--outcome partial" in said, said
        assert _frun(run, "finish", run_id, "--outcome", "partial")[0] == 0
        result = run.run("result", run_id)
    else:
        result = lab(world).run("run", QUESTION)
    assert result["lifecycle_state"] == "partial", result
    assert result["objective_satisfied"] is False
    assert "contradicts" in _open_questions(result)[QUESTION]


@pytest.mark.parametrize("pages", [1, 3])
def test_a_firecrawl_that_hangs_on_every_page_pauses_the_run(
    lab: Any, pages: int
) -> None:
    texts = [OTHER, "The console log is kept for a week.", ANSWER][-pages:]
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", *texts)]))
    env = {"FIRECRAWL_EXTRACTION_CANDIDATE_TIMEOUT_SECONDS": "1"}
    run.world.hanging = {"scrape"}
    result = run.run("run", QUESTION, **env)
    _assert_paused(result, "Firecrawl")
    run.world.hanging = set()
    _assert_completed(run.run("continue", result["run_id"]), run.world, ANSWER)


@pytest.mark.parametrize("how", ["hang", "gateway error"])
def test_pages_that_never_get_a_reply_do_not_pause_a_run_for_ever(
    lab: Any, how: str
) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)]))
    env = {"FIRECRAWL_EXTRACTION_CANDIDATE_TIMEOUT_SECONDS": "1"}
    if how == "hang":
        run.world.hanging = {"scrape"}
    else:
        env, run.world.no_reply = {}, set(run.world.pages)
    result = run.run("run", QUESTION, **env)
    for _ in range(2):
        _assert_paused(result, "Firecrawl")
        result = run.run("continue", result["run_id"], **env)
    assert result["lifecycle_state"] == "partial", result
    said = " ".join(result["handoff"]["limitations"])
    assert "2 of the 2 pages chosen could not be read" in said, said
    assert ("no result within 1 s)" if how == "hang" else "502") in said, said
    assert "preflight" not in said


def test_one_slow_page_does_not_pause_a_run(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)]))
    env = {"FIRECRAWL_EXTRACTION_CANDIDATE_TIMEOUT_SECONDS": "1"}
    run.world.slow = {url for url, text in run.world.pages.items() if text == OTHER}
    _assert_completed(run.run("run", QUESTION, **env), run.world, ANSWER)


def test_searches_that_are_always_rejected_do_not_pause_a_run_for_ever(
    lab: Any,
) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run.world.failing_search = "round"
    result = run.run("run", QUESTION)
    for _ in range(2):
        _assert_paused(result, "Firecrawl")
        result = run.run("continue", result["run_id"])
    assert result["lifecycle_state"] == "partial" and result["exit"] == 0, result
    assert "500" in " ".join(result["limitations"]), result


@pytest.mark.parametrize("step", ["claims", "bindings"])
def test_unusable_answers_do_not_block_a_run_for_ever(lab: Any, step: str) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run.world.nonsense = {step}
    result = run.run("run", QUESTION)
    for _ in range(2):
        assert result["disposition"] == "blocked", result
        assert "unusable" in " ".join(result["diagnostics"]), result
        result = run.run("continue", result["run_id"])
    assert result["lifecycle_state"] == "partial" and result["exit"] == 0, result
    assert _statements(result) == []
    assert "unusable" in " ".join(result["handoff"]["limitations"]), result


@pytest.mark.parametrize("step", ["claims", "bindings"])
def test_a_run_goes_on_after_an_unusable_answer(lab: Any, step: str) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run.world.nonsense = {step}
    result = run.run("run", QUESTION)
    assert result["disposition"] == "blocked", result
    run.world.nonsense = set()
    _assert_completed(run.run("continue", result["run_id"]), run.world, ANSWER)


def test_frun_cancel_explains_that_a_run_has_ended(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run_id = run.run("run", QUESTION)["run_id"]
    code, said = _frun(run, "cancel", run_id)
    assert code == 1 and "ERROR" in said and "completed" in said, said
    assert "Traceback" not in said
    assert run.run("result", run_id)["lifecycle_state"] == "completed"


@pytest.mark.parametrize("step", ["claims", "bindings"])
def test_a_curated_run_can_end_as_partial_when_no_answer_is_ever_usable(
    lab: Any, step: str
) -> None:
    run, run_id = _curated(lab, _half_answered())
    run.world.nonsense = {step}
    finish = ("finish", run_id, "--outcome", "partial")
    assert [_frun(run, *finish)[0] for _ in range(3)] == [1, 1, 0]
    result = run.run("result", run_id)
    assert _statements(result) == []
    assert "unusable" in " ".join(result["handoff"]["limitations"]), result


@pytest.mark.parametrize("step", ["claims", "bindings"])
def test_an_unusable_answer_in_a_later_round_keeps_the_earlier_answers(
    lab: Any, step: str
) -> None:
    rounds = [_pages("port", ANSWER), _pages("other", OTHER)]
    run = lab(World({QUESTION: ANSWER, SECOND_QUESTION: SECOND_ANSWER}, rounds))
    run.world.stop_at("plan", 2)
    process = run.start("run", BOTH)
    assert run.world.wait_until_stopped()
    run.world.nonsense = {step}
    run.world.release()
    result = run.finish(process)
    for _ in range(2):
        assert result["disposition"] == "blocked", result
        result = run.run("continue", result["run_id"])
    assert result["lifecycle_state"] == "partial", result
    assert _statements(result) == [ANSWER]
    assert set(_open_questions(result)) == {SECOND_QUESTION}
    code, verdict = _integrity(run, result["run_id"])
    assert (code, verdict["overall_status"]) == (0, "pass"), verdict


def test_a_silent_page_is_read_again_if_firecrawl_then_goes_down(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)]))
    env = {"FIRECRAWL_EXTRACTION_CANDIDATE_TIMEOUT_SECONDS": "1"}
    # One page runs out of time while the other finds Firecrawl gone.
    run.world.slow = {url for url, text in run.world.pages.items() if text == ANSWER}
    run.world.down = {"scrape"}
    result = run.run("run", QUESTION, **env)
    _assert_paused(result, "Firecrawl")
    assert run.sql("SELECT count(*) FROM extraction_attempts") == [(0,)]
    run.world.down = run.world.slow = set()
    _assert_completed(run.run("continue", result["run_id"]), run.world, ANSWER)


def test_a_slow_round_reads_four_pages_at_a_time(lab: Any) -> None:
    texts = [f"Page {number} says nothing useful." for number in range(7)]
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, *texts)]))
    run.world.slow = set(run.world.pages)
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
    assert run.world.events["scrape"] > 4
    assert run.world.most_at_once == 4


def test_finished_pages_are_kept_if_a_run_is_killed_during_a_slow_one(
    lab: Any,
) -> None:
    texts = [f"Page {number} says nothing useful." for number in range(6)]
    world = World({QUESTION: ANSWER}, [_pages("docs", ANSWER, *texts)])
    run = lab(world)
    world.stop_at("scrape", 1)
    process = run.start("run", QUESTION)
    assert world.wait_until_stopped()
    others = len(texts)
    for _ in range(100):
        if run.sql("SELECT count(*) FROM extraction_attempts") == [(others,)]:
            break
        time.sleep(0.1)
    run_id = run.kill(process)
    _assert_completed(run.run("continue", run_id), world, ANSWER)
    assert sorted(world.reads.values()) == [1] * others + [2], world.reads


def test_a_repeated_question_is_answered_from_the_store_without_a_search(
    lab: Any,
) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER, OTHER)]))
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
    run.world.down.add("search")
    before = run.world.events["scrape"]
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
    assert run.world.events["scrape"] == before


def test_a_very_large_page_does_not_stop_this_or_a_later_run(lab: Any) -> None:
    changelog = "\n\n".join(f"Entry {n}: " + "x" * 5000 for n in range(1100))
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", f"{ANSWER}\n\n{changelog}")]))
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
    run.world.down.add("search")
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)


def test_many_saved_pages_that_do_not_answer_leave_room_for_new_ones(lab: Any) -> None:
    other = "Which default port of Zeddb is what?"
    saved = [
        f"What is the default port of Zeddb? Note {n} is silent." for n in range(45)
    ]
    world = World({other: "Nobody says."}, [])
    run = lab(world)
    for number in range(5):
        pages = _pages(f"old{number}", *saved[number * 9 : number * 9 + 9])
        world.pages |= pages
        world.rounds = [pages]
        run.run("run", f"{other} {number}")
    world.answers = {QUESTION: ANSWER}
    new = _pages("new", ANSWER, *[f"Port page {n}." for n in range(8)])
    world.pages |= new
    world.rounds = [new]
    _assert_completed(run.run("run", QUESTION), world, ANSWER)
    ((kept,),) = run.sql(
        "SELECT max(candidate_count) FROM corpus_budget_checks "
        "WHERE phase='completion_admission'"
    )
    # Retained selection is bounded to 12 candidates and carries at most 8
    # alongside freshly acquired pages, leaving full room for new pages.
    assert 12 < kept <= 25


def test_a_page_read_too_long_ago_does_not_answer_without_a_search(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
    run.sql(
        "UPDATE asset_snapshots SET retrieved_at = retrieved_at - interval '8 days' "
        "RETURNING id"
    )
    run.sql(
        "UPDATE research_run_assets SET metadata = jsonb_set(metadata, "
        "'{temporal_provenance,retrieved_at}', to_jsonb((now() - interval '8 days')"
        "::text)) WHERE metadata ? 'temporal_provenance' RETURNING run_id"
    )
    before = run.world.events["search"]
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
    assert run.world.events["search"] > before
    # It was read again and had not changed, so it counts as fresh.
    run.world.down.add("search")
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)


def test_an_answer_cites_every_page_that_states_it(lab: Any) -> None:
    pages = {**_pages("maker", ANSWER), **_pages("reviewer", ANSWER)}
    run = lab(World({QUESTION: ANSWER}, [pages]))
    result = run.run("run", QUESTION)
    _assert_completed(result, run.world, ANSWER)
    ready = result["handoff"]["citation_ready"]
    url_of = {item["passage_ref"]: item["source_url"] for item in ready["passages"]}
    cited = [url_of[ref] for item in ready["bindings"] for ref in item["passage_refs"]]
    assert sorted(cited) == sorted(pages)


def test_an_answer_can_cite_two_passages_of_one_page(lab: Any) -> None:
    text = f"{ANSWER}\n\n{FILLER * 20}\n\n## Summary\n\n{ANSWER}"
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", text)]))
    result = run.run("run", QUESTION)
    _assert_completed(result, run.world, ANSWER)
    assert len(result["handoff"]["citation_ready"]["bindings"]) == 2


def test_an_answer_citing_an_unknown_passage_is_refused(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run.world.extra_citations = ["00000000-0000-4000-8000-000000000001"]
    result = run.run("run", QUESTION)
    assert result.get("lifecycle_state") != "completed"
    assert _statements(result) == []


def test_a_check_that_skips_a_cited_passage_is_asked_again(lab: Any) -> None:
    pages = {**_pages("maker", ANSWER), **_pages("reviewer", ANSWER)}
    run = lab(World({QUESTION: ANSWER}, [pages]))
    run.world.unchecked_citations = 1
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
    assert run.world.events["bindings"] == 2
    ((judged,),) = run.sql(
        "SELECT jsonb_array_length(payload->'claim_evidence_bindings') "
        "FROM evidence_packets ORDER BY packet_revision DESC LIMIT 1"
    )
    assert judged == 2


def _plan_dates(run: Lab) -> tuple[Any, ...]:
    return run.sql(
        "SELECT payload->>'temporal_basis', payload->'time_window'->>'start', "
        "payload->'time_window'->>'end' FROM research_specs"
    )[0]


def _today(days_ago: int = 0) -> Any:
    return datetime.now(UTC).date() - timedelta(days=days_ago)


def test_a_question_about_now_uses_the_date_of_the_run(lab: Any) -> None:
    question = "Who is the current keeper of Zeddb?"
    answer = "The keeper of Zeddb is Ada."
    run = lab(World({question: answer}, [_pages("docs", answer)]))
    run.world.temporal = {"kind": "as_of"}
    before = str(_today())
    _assert_completed(run.run("run", question), run.world, answer)
    basis, start, end = _plan_dates(run)
    assert basis == "current_as_of"
    assert start == end
    assert before <= start <= str(_today())
    (sent,) = [p for _, p in run.world.prompts if '"coverage_items"' in p]
    assert before <= _json_after(sent)["today"] <= str(_today())


def test_a_date_named_in_the_question_is_kept(lab: Any) -> None:
    question = "Who was the keeper of Zeddb as of 1 March 2021?"
    answer = "Ada kept Zeddb from 2019 to 2023."
    run = lab(World({question: answer}, [_pages("docs", answer)]))
    run.world.temporal = {"kind": "as_of", "end": "2021-03-01"}
    _assert_completed(run.run("run", question), run.world, answer)
    assert _plan_dates(run) == ("current_as_of", "2021-03-01", "2021-03-01")


def test_a_question_about_an_event_can_be_answered_by_any_page(lab: Any) -> None:
    question = "Who won the 2022 Zeddb cup?"
    answer = "Ada won the 2022 Zeddb cup."
    run = lab(World({question: answer}, [_pages("docs", answer)]))
    run.world.temporal = {"kind": "event", "start": "2022-01-01", "end": "2022-12-31"}
    _assert_completed(run.run("run", question), run.world, answer)
    assert _plan_dates(run) == ("event_within", "2022-01-01", "2022-12-31")


@pytest.mark.parametrize("days_ago", [20, 200, None])
@pytest.mark.parametrize(
    "period",
    [
        {"kind": "published_or_updated", "last_quantity": 3, "last_unit": "month"},
        {"kind": "published", "last_quantity": 3, "last_unit": "month"},
        {"kind": "published", "start": str(_today(90)), "end": None},
    ],
    ids=["updated", "published", "since"],
)
def test_a_period_in_the_question_has_to_be_met(
    lab: Any, days_ago: int | None, period: dict[str, Any]
) -> None:
    stated = f"**Release date:** {_today(days_ago):%b. %d, %Y}\n\n" if days_ago else ""
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", f"{stated}{ANSWER}")]))
    run.world.temporal = period
    result = run.run("run", QUESTION)
    if days_ago == 20:
        _assert_completed(result, run.world, ANSWER)
        return
    _assert_ended_without(result, "the period the question sets")


def test_a_period_that_has_not_begun_ends_with_that_reason(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run.world.temporal = {"kind": "published", "start": f"{_today(-40)}"}
    result = run.run("run", QUESTION)
    _assert_ended_without(result, "the period the question sets")


def _assert_ended_without(result: dict[str, Any], reason: str) -> None:
    """The run ended by itself, says what was missing, and claims nothing."""
    assert (result["lifecycle_state"], result["exit"]) == ("partial", 0), result
    assert result["action_id"] is None
    assert result["objective_satisfied"] is False
    limitations = json.dumps(result["handoff"]["limitations"])
    assert reason in limitations
    assert "before any evidence was checked" not in limitations


def test_a_named_page_that_cannot_be_read_ends_the_run(lab: Any) -> None:
    pages = _pages("docs", ANSWER, OTHER)
    run = lab(World({QUESTION: ANSWER}, [pages]))
    run.world.named_pages = ["https://docs2.example.org/manual/settings"]
    run.world.unreadable = set(run.world.named_pages)
    _assert_ended_without(run.run("run", QUESTION), "the exact page the question names")


@pytest.mark.parametrize("status_code", [404, 410])
def test_a_missing_exact_url_short_circuits_with_http_status_and_no_search(
    lab: Any, status_code: int
) -> None:
    missing = "https://docs2.example.org/manual/this-page-does-not-exist.html"
    pages = _pages("docs", ANSWER, OTHER)
    run = lab(World({QUESTION: ANSWER}, [pages]))
    run.world.named_pages = [missing]
    run.world.http_statuses[missing] = status_code

    result = run.run("run", f"Using {missing}, {QUESTION}")

    _assert_ended_without(result, "the exact page the question names")
    limitations = json.dumps(result["handoff"]["limitations"])
    assert str(status_code) in limitations, limitations
    assert missing in limitations, limitations
    assert run.world.events["search"] == 0, run.world.events
    assert run.world.reads[missing] == 1, run.world.reads


def test_multi_url_mixed_prompt_fetches_both_and_reports_404_even_if_model_drops_urls(
    lab: Any,
) -> None:
    present = "https://docs2.example.org/manual/present.html"
    missing = "https://docs2.example.org/manual/does-not-exist-999.html"
    pages = {present: ANSWER}
    run = lab(World({QUESTION: ANSWER}, [pages]))
    # Leave run.world.named_pages empty so the model stub emits exact_source_requirements=[].
    run.world.named_pages = []
    run.world.http_statuses[missing] = 404

    result = run.run(
        "run",
        f"Using {present} and {missing}, {QUESTION}",
    )

    _assert_ended_without(result, "the exact page the question names")
    limitations = json.dumps(result["handoff"]["limitations"])
    assert "404" in limitations, limitations
    assert missing in limitations, limitations
    assert run.world.events["search"] == 0, run.world.events
    assert run.world.reads[present] == 1, run.world.reads
    assert run.world.reads[missing] == 1, run.world.reads


def test_unowned_conceptual_question_completes_without_primary_owner(lab: Any) -> None:
    question = "What are the main trade-offs between HNSW and IVF vector indexes?"
    answer = "HNSW offers higher recall and lower query latency at higher memory cost, while IVF uses less memory."
    pages = {
        "https://techblog.example/hnsw-vs-ivf": f"{answer} {FILLER}",
        "https://guide.example/vector-indexes": f"{answer} {FILLER}",
    }
    run = lab(World({question: answer}, [pages]))
    run.world.unowned_questions = {question}

    result = run.run("run", question)

    assert result["outcome"] == "completed", result
    assert "no primary or controlling source" not in json.dumps(result["handoff"])


def test_mixed_unowned_and_owned_questions_complete_when_owned_cites_primary(
    lab: Any,
) -> None:
    q_unowned = "What is the official capital of Exampleland?"
    a_unowned = "The official capital of Exampleland is Rivercity."
    q_owned = "What is the default port of ZedDB?"
    a_owned = "ZedDB listens on port 54321 by default."
    pages = {
        "https://geography.example/exampleland": f"{a_unowned} {FILLER}",
        "https://zeddb.example/docs/ports": f"{a_owned} {FILLER}",
    }
    run = lab(World({q_unowned: a_unowned, q_owned: a_owned}, [pages]))
    run.world.unowned_questions = {q_unowned}
    run.world.official_rounds = 0  # Force owned question to require zeddb.example

    result = run.run("run", f"{q_unowned} And {q_owned}")

    assert result["outcome"] == "completed", result
    assert result["handoff"]["unresolved_items"] == []
    assert "no primary or controlling source" not in json.dumps(result["handoff"])


def test_mixed_unowned_and_owned_questions_stay_partial_when_owned_lacks_primary(
    lab: Any,
) -> None:
    q_unowned = "What is the official capital of Exampleland?"
    a_unowned = "The official capital of Exampleland is Rivercity."
    q_owned = "What is the default port of ZedDB?"
    a_owned = "ZedDB listens on port 54321 by default."
    pages = {
        "https://geography.example/exampleland": f"{a_unowned} {FILLER}",
        "https://hosting.example/zeddb-ports": f"{a_owned} {FILLER}",
    }
    run = lab(World({q_unowned: a_unowned, q_owned: a_owned}, [pages]))
    run.world.unowned_questions = {q_unowned}
    run.world.official_rounds = 0  # Owned question requires zeddb.example (missing)

    result = run.run("run", f"{q_unowned} And {q_owned}")

    assert result["outcome"] == "partial", result
    assert "no primary or controlling source" in json.dumps(
        result["handoff"]["unresolved_items"]
    )


def test_multi_question_round_batches_candidate_labeling_into_one_call(
    lab: Any,
) -> None:
    q1 = "What is the default port of ZedDB?"
    q2 = "What is the default cache size of ZedDB?"
    q3 = "What is the default log level of ZedDB?"
    a1 = "ZedDB listens on port 54321 by default."
    a2 = "ZedDB uses a 256 MB cache by default."
    a3 = "ZedDB logs at info level by default."
    pages = {
        "https://docs.zeddb.example.org/port": a1,
        "https://docs.zeddb.example.org/cache": a2,
        "https://docs.zeddb.example.org/logging": a3,
    }
    world = World(
        {q1: a1, q2: a2, q3: a3},
        [pages],
        only_for={
            "https://docs.zeddb.example.org/port": "port",
            "https://docs.zeddb.example.org/cache": "cache",
            "https://docs.zeddb.example.org/logging": "log",
        },
    )

    result = lab(world).run("run", f"{q1} {q2} {q3}")

    assert result["lifecycle_state"] == "completed", result
    assert world.events["search"] >= 3, world.events
    assert world.events["labels"] == 1, world.events


def test_a_named_page_is_fetched_when_only_other_pages_are_saved(lab: Any) -> None:
    named = "https://zeddb.example.org/manual/ports"
    first, second = _pages("docs", ANSWER, OTHER), {named: f"{ANSWER} Always."}
    run = lab(World({QUESTION: ANSWER}, [first]))
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
    run.world.pages |= second
    run.world.rounds = [second]
    run.world.named_pages = [named]
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
    assert run.world.reads[named] == 1


OLD_PAGE = f"**Release date:** Jan. 5, 2020\n\n{ANSWER}"
RECENTLY = {"kind": "published", "last_quantity": 3, "last_unit": "month"}


@pytest.mark.parametrize(
    ("table", "when", "write"),
    [
        (
            "research_events",
            "NEW.event_type = 'evidence.temporal_coverage_gap'",
            "INSERT",
        ),
        ("research_runs", "NEW.state = 'partial'", "UPDATE"),
    ],
    ids=["noting the gap", "ending"],
)
def test_a_run_killed_while_it_ends_without_a_dated_page_ends_the_same(
    lab: Any, table: str, when: str, write: str
) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", OLD_PAGE)]))
    run.world.temporal = RECENTLY
    run_id = run.kill_before_write(["run", QUESTION], table, when, write)
    both = [run.start("continue", run_id) for _ in range(2)]
    results = [run.finish(process) for process in both]
    if not any(item["lifecycle_state"] == "partial" for item in results):
        results = [run.run("continue", run_id)]
    ended = [item for item in results if item["lifecycle_state"] == "partial"]
    for result in [*ended, run.run("continue", run_id)]:
        _assert_ended_without(result, "the period the question sets")
    assert run.world.events["scrape"] == 1


@pytest.mark.parametrize(
    "kind",
    [
        "candidate_budget_authorization",
        "material_scope_change_required",
        "semantic_resolution_required",
    ],
)
def test_a_run_an_older_version_left_waiting_goes_on(lab: Any, kind: str) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run.world.stop_at("scrape")
    run_id = run.kill(run.start("run", QUESTION))
    with connect(run.dsn) as connection:
        connection.execute(
            """INSERT INTO operator_actions(
                   id,external_action_id,run_id,lifecycle_revision,action_kind,status,
                   policy_version,authority_fingerprint,creation_payload,creation_sha256)
               SELECT gen_random_uuid(),'oa_'||repeat('a',32),id,lifecycle_revision,%s,
                      'pending','operator-action-policy-v1',repeat('a',64),
                      '{"internal": {}, "public": {}}',repeat('b',64)
                 FROM research_runs""",
            (kind,),
        )
    _assert_completed(run.run("continue", run_id), run.world, ANSWER)
    assert run.sql("SELECT status FROM operator_actions") == [("superseded",)]


def test_a_page_selection_an_older_version_left_waiting_is_read(lab: Any) -> None:
    """Older versions kept too many generic pages back until a person agreed."""
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run.world.stop_at("scrape")
    run_id = run.kill(run.start("run", QUESTION))
    # The older version recorded other details, so its check has another digest.
    trigger = "ALTER TABLE corpus_budget_checks {} TRIGGER USER"
    with connect(run.dsn) as connection:
        connection.execute(trigger.format("DISABLE"))
        connection.execute(
            """UPDATE corpus_budget_checks SET content_sha256=repeat('a',64),
           accepted_without_override=false, soft_violations=
           '[{"limit_name": "max_generic_page_share", "message": "too many"}]'"""
        )
        connection.execute(trigger.format("ENABLE"))
        # The older version waited before it began to read the pages.
        connection.execute("ALTER TABLE research_run_transitions DISABLE TRIGGER USER")
        connection.execute(
            "DELETE FROM research_run_transitions WHERE next_state='extracting'"
        )
        connection.execute("ALTER TABLE research_run_transitions ENABLE TRIGGER USER")
        connection.execute(
            "UPDATE research_runs SET state='acquiring', "
            "lifecycle_revision=lifecycle_revision-1"
        )
    _assert_completed(run.run("continue", run_id), run.world, ANSWER)


@pytest.mark.parametrize("relationship", ["supports", "qualifies"])
@pytest.mark.parametrize("status", ["supported", "qualified"])
def test_an_answer_counts_whichever_way_the_check_words_it(
    lab: Any, status: str, relationship: str
) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run.world.verdict = (status, relationship)
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)


def test_a_check_that_reaches_no_verdict_can_be_repeated(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run.world.verdict = ("unassessed", "supports")
    result = run.run("run", QUESTION)
    assert result["exit"] == 75, result
    run.world.verdict = ("supported", "supports")
    _assert_completed(run.run("continue", result["run_id"]), run.world, ANSWER)


@pytest.mark.parametrize("broken", ["\ud800", "\x00"])
def test_a_broken_character_does_not_stop_a_run(lab: Any, broken: str) -> None:
    text = f"{broken}{ANSWER} It ends with {broken} here."
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", text)]))
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)


def test_unclear_wording_does_not_stop_a_run(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run.world.ambiguities = ["Zeddb may be the database or the band."]
    result = run.run("run", QUESTION)
    _assert_completed(result, run.world, ANSWER)
    seen = result["handoff"]["objective_authority"]["ambiguities"]
    assert seen == run.world.ambiguities


@pytest.mark.parametrize("saved", [False, True])
def test_home_and_reference_pages_can_answer(lab: Any, saved: bool) -> None:
    pages = {
        "https://zeddb.example.org/": ANSWER,
        "https://en.wikipedia.org/wiki/Zeddb": f"{ANSWER} It is small.",
        **_pages("rice", *(f"What rice needs is water. Tip {n}." for n in range(3))),
    }
    run = lab(World({QUESTION: ANSWER}, [pages]))
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
    if saved:
        _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
        assert run.world.events["search"] == 1


@pytest.mark.parametrize("killed", [False, True])
def test_a_later_round_does_not_lose_an_earlier_answer(lab: Any, killed: bool) -> None:
    """New pages that match the words better may not push out what answered."""
    chatter = f"{QUESTION} The default port of Zeddb is what everyone asks. " * 40
    sections = "\n\n".join(f"## Part {n}\n\n{n} {chatter}" for n in range(60))
    talk = "\n\n".join(f"## Talk {n}\n\n{n} {chatter}" for n in range(4))
    first = f"{talk}\n\n## Facts\n\n{ANSWER} {FILLER * 12}"
    answers = {QUESTION: ANSWER, SECOND_QUESTION: SECOND_ANSWER}
    run = lab(
        World(
            answers,
            [
                _pages("docs", first),
                _pages("late", f"{SECOND_ANSWER}\n\n{sections}"),
            ],
        )
    )
    if killed:
        run.world.stop_at("bindings", 2)
        run_id = run.kill(run.start("run", BOTH))
        result = run.run("continue", run_id)
    else:
        result = run.run("run", BOTH)
    _assert_completed(result, run.world, ANSWER, SECOND_ANSWER)


def test_one_long_page_does_not_hide_what_the_others_say(lab: Any) -> None:
    """Neither when the pages are new, nor when a later run finds them saved."""
    chatter = f"{QUESTION} {SECOND_QUESTION} Everyone asks. " * 40
    sections = "\n\n".join(f"## Part {n}\n\n{n} {chatter}" for n in range(130))
    facts = f"{ANSWER} {SECOND_ANSWER} {FILLER * 3}"
    run = lab(
        World(
            {QUESTION: ANSWER, SECOND_QUESTION: SECOND_ANSWER},
            [{**_pages("long", sections), **_pages("docs", facts)}],
        )
    )
    _assert_completed(run.run("run", BOTH), run.world, ANSWER, SECOND_ANSWER)
    searches = run.world.events["search"]
    _assert_completed(run.run("run", BOTH), run.world, ANSWER, SECOND_ANSWER)
    assert run.world.events["search"] == searches, "the saved pages hold the answer"


@pytest.mark.parametrize("table", ["search_responses", "asset_snapshots"])
def test_a_file_saved_just_before_a_kill_is_used_when_the_run_goes_on(
    lab: Any, table: str
) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    run_id = run.kill_before_write(["run", QUESTION], table)
    assert _stored_files(run)["unreferenced_inventory"]
    _assert_completed(run.run("continue", run_id), run.world, ANSWER)


def test_damage_to_any_stored_file_is_found(lab: Any) -> None:
    run = lab(World({QUESTION: ANSWER}, [_pages("docs", ANSWER)]))
    _assert_completed(run.run("run", QUESTION), run.world, ANSWER)
    files = [p for p in Path(run.env["BLOB_ROOT"]).rglob("*") if p.is_file()]
    assert len(files) >= 3, "a search response, a page as received, and its text"
    for file in files:
        content = file.read_bytes()
        file.write_bytes(b"damaged")
        (fault,) = _stored_files(run)["missing_or_corrupt"]
        assert fault["sha256"] == file.name
        file.write_bytes(content)
