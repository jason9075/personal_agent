"""SQLite-backed node-first workflow graph storage."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class WorkflowNode:
    id: str
    name: str
    description: str
    model_name: str | None
    start_node: bool
    enabled: bool
    executor_path: str
    pre_hook_path: str | None
    post_hook_path: str | None
    node_prompt_path: str | None
    use_prev_output: bool
    timeout_seconds: int


@dataclass(frozen=True)
class WorkflowEdge:
    id: int
    from_node_id: str
    to_node_id: str


@dataclass(frozen=True)
class WorkflowGraph:
    nodes: list[WorkflowNode]
    edges: list[WorkflowEdge]

    def enabled_nodes(self) -> list[WorkflowNode]:
        return [node for node in self.nodes if node.enabled]

    def node_by_id(self, node_id: str) -> WorkflowNode | None:
        return next((node for node in self.nodes if node.id == node_id), None)

    def start_node(self) -> WorkflowNode | None:
        return next((node for node in self.nodes if node.start_node and node.enabled), None)

    def outgoing(self, from_node_id: str) -> list[WorkflowEdge]:
        return [edge for edge in self.edges if edge.from_node_id == from_node_id]

    def candidate_targets(self, from_node_id: str) -> list[WorkflowNode]:
        candidate_ids = [edge.to_node_id for edge in self.outgoing(from_node_id)]
        return [node for node in self.enabled_nodes() if node.id in candidate_ids]


_SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_nodes (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    start_node INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    executor_path TEXT NOT NULL DEFAULT '',
    pre_hook_path TEXT NOT NULL DEFAULT '',
    post_hook_path TEXT NOT NULL DEFAULT '',
    node_prompt_path TEXT NOT NULL DEFAULT '',
    use_prev_output INTEGER NOT NULL DEFAULT 1,
    timeout_seconds INTEGER NOT NULL DEFAULT 600
);

CREATE TABLE IF NOT EXISTS workflow_edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    from_node_id TEXT NOT NULL,
    to_node_id TEXT NOT NULL,
    FOREIGN KEY (from_node_id) REFERENCES workflow_nodes(id),
    FOREIGN KEY (to_node_id) REFERENCES workflow_nodes(id)
);
"""


_SEED_NODES: list[WorkflowNode] = [
    WorkflowNode(
        id="bose-router",
        name="Bose Control Router",
        description="Interpret commands in the dedicated Bose control channel using Luna Max.",
        model_name="gpt-6-luna",
        start_node=False,
        enabled=True,
        executor_path="nodes/bose-router/run.py",
        pre_hook_path=None,
        post_hook_path=None,
        node_prompt_path="nodes/bose-router/node.md",
        use_prev_output=False,
        timeout_seconds=120,
    ),
    WorkflowNode(
        id="bose-player",
        name="Bose YouTube Player",
        description="Play YouTube audio on the local Bose speaker by video URL or title; stop, pause, resume, adjust volume, or check playback.",
        model_name=None,
        start_node=False,
        enabled=True,
        executor_path="nodes/bose-player/run.py",
        pre_hook_path=None,
        post_hook_path=None,
        node_prompt_path=None,
        use_prev_output=False,
        timeout_seconds=180,
    ),
    WorkflowNode(
        id="intent-router",
        name="Intent Router",
        description="Top-level entry node. Either reply directly or delegate to a reachable domain node.",
        model_name="gpt-6.1-sol",
        start_node=True,
        enabled=True,
        executor_path="nodes/intent-router/run.py",
        pre_hook_path=None,
        post_hook_path=None,
        node_prompt_path="nodes/intent-router/node.md",
        use_prev_output=False,
        timeout_seconds=120,
    ),
    WorkflowNode(
        id="finance",
        name="Finance",
        description="Handles finance questions and finance report generation.",
        model_name="gpt-6.1-sol",
        start_node=False,
        enabled=True,
        executor_path="nodes/finance/run.py",
        pre_hook_path=None,
        post_hook_path=None,
        node_prompt_path="nodes/finance/node.md",
        use_prev_output=True,
        timeout_seconds=180,
    ),
    WorkflowNode(
        id="finance-report",
        name="Finance Report",
        description="Download the selected finance RSS episode, transcribe audio, and generate a markdown digest.",
        model_name="gpt-6.1-sol",
        start_node=False,
        enabled=True,
        executor_path="nodes/finance-report/run.py",
        pre_hook_path=None,
        post_hook_path=None,
        node_prompt_path="nodes/finance-report/node.md",
        use_prev_output=True,
        timeout_seconds=7200,
    ),
    WorkflowNode(
        id="schedule",
        name="Schedule",
        description="Manage scheduled bot jobs, including finance reports and generic workflow tasks.",
        model_name=None,
        start_node=False,
        enabled=True,
        executor_path="nodes/schedule/run.py",
        pre_hook_path=None,
        post_hook_path=None,
        node_prompt_path=None,
        use_prev_output=True,
        timeout_seconds=60,
    ),
    WorkflowNode(
        id="echo",
        name="Echo",
        description="Testing node that returns the extracted text directly.",
        model_name=None,
        start_node=False,
        enabled=True,
        executor_path="nodes/echo/run.py",
        pre_hook_path=None,
        post_hook_path=None,
        node_prompt_path=None,
        use_prev_output=True,
        timeout_seconds=30,
    ),
    WorkflowNode(
        id="node-creator",
        name="Node Creator",
        description="Create or update workflow nodes via natural language. LLM generates run.py and registers the node.",
        model_name="gpt-6.1-sol",
        start_node=False,
        enabled=True,
        executor_path="nodes/node-creator/run.py",
        pre_hook_path=None,
        post_hook_path="nodes/node-creator/post_hook.py",
        node_prompt_path="nodes/node-creator/node.md",
        use_prev_output=False,
        timeout_seconds=300,
    ),
    WorkflowNode(
        id="webfetch",
        name="Web Fetch",
        description="Fetch a regular web page URL with Playwright and extract the page's main text content.",
        model_name=None,
        start_node=False,
        enabled=True,
        executor_path="nodes/webfetch/run.py",
        pre_hook_path=None,
        post_hook_path=None,
        node_prompt_path=None,
        use_prev_output=True,
        timeout_seconds=60,
    ),
    WorkflowNode(
        id="webfetch-summary",
        name="Web Fetch Summary",
        description="Summarize fetched web page text according to the user's requested focus or output format.",
        model_name="gpt-6.1-sol",
        start_node=False,
        enabled=True,
        executor_path="nodes/webfetch-summary/run.py",
        pre_hook_path=None,
        post_hook_path=None,
        node_prompt_path="nodes/webfetch-summary/node.md",
        use_prev_output=True,
        timeout_seconds=300,
    ),
    WorkflowNode(
        id="yt-fetch",
        name="YouTube Fetch",
        description="Download a YouTube video's audio and transcribe it with Whisper before passing the transcript downstream.",
        model_name=None,
        start_node=False,
        enabled=True,
        executor_path="nodes/yt-fetch/run.py",
        pre_hook_path=None,
        post_hook_path=None,
        node_prompt_path=None,
        use_prev_output=True,
        timeout_seconds=7200,
    ),
    WorkflowNode(
        id="yt-summary",
        name="YouTube Summary",
        description="Summarize a YouTube transcript according to the user's requested focus or output format.",
        model_name="gpt-6.1-sol",
        start_node=False,
        enabled=True,
        executor_path="nodes/yt-summary/run.py",
        pre_hook_path=None,
        post_hook_path=None,
        node_prompt_path="nodes/yt-summary/node.md",
        use_prev_output=True,
        timeout_seconds=300,
    ),
    WorkflowNode(
        id="image-analysis",
        name="Image Analysis",
        description="Analyze Discord image attachments according to the user's request, such as reading text, describing content, extracting key points, comparing images, or answering image-related questions.",
        model_name="gpt-6.1-sol",
        start_node=False,
        enabled=True,
        executor_path="nodes/image-analysis/run.py",
        pre_hook_path=None,
        post_hook_path=None,
        node_prompt_path="nodes/image-analysis/node.md",
        use_prev_output=False,
        timeout_seconds=300,
    ),
]

_SEED_EDGES: list[tuple[str, str]] = [
    ("intent-router", "bose-router"),
    ("bose-router", "bose-player"),
    ("intent-router", "finance"),
    ("intent-router", "echo"),
    ("intent-router", "node-creator"),
    ("intent-router", "schedule"),
    ("intent-router", "webfetch"),
    ("intent-router", "yt-fetch"),
    ("intent-router", "image-analysis"),
    ("finance", "finance-report"),
    ("webfetch", "webfetch-summary"),
    ("yt-fetch", "yt-summary"),
]


def ensure_workflow_db(db_path: Path) -> None:
    """Create tables and seed the base workflow when the DB is empty."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.executescript(_SCHEMA)
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS workflow_single_start_node
            ON workflow_nodes(start_node)
            WHERE start_node = 1
            """
        )
        _seed_nodes_and_edges(conn)
        _migrate_ensure_node_creator(conn)
        _migrate_ensure_media_nodes(conn)
        _migrate_ensure_image_analysis_node(conn)
        _migrate_ensure_bose_player(conn)
        _migrate_ensure_bose_router(conn)
        _migrate_clear_unused_model_names(conn)
        _migrate_update_finance_description(conn)
        conn.commit()


def _migrate_ensure_node_creator(conn: sqlite3.Connection) -> None:
    """Idempotent migration: ensure node-creator node and its edge exist."""
    node_creator = next((n for n in _SEED_NODES if n.id == "node-creator"), None)
    if node_creator is None:
        return
    exists = conn.execute(
        "SELECT 1 FROM workflow_nodes WHERE id = ?", (node_creator.id,)
    ).fetchone()
    if not exists:
        _upsert_node_conn(conn, node_creator)
    edge_exists = conn.execute(
        "SELECT 1 FROM workflow_edges WHERE from_node_id = ? AND to_node_id = ?",
        ("intent-router", "node-creator"),
    ).fetchone()
    if not edge_exists:
        conn.execute(
            "INSERT INTO workflow_edges (from_node_id, to_node_id) VALUES (?, ?)",
            ("intent-router", "node-creator"),
        )


def _migrate_ensure_media_nodes(conn: sqlite3.Connection) -> None:
    """Idempotent migration: ensure fetch/summary nodes and edges exist."""
    seed_nodes = {node.id: node for node in _SEED_NODES}
    for node_id in ("webfetch", "webfetch-summary", "yt-fetch", "yt-summary"):
        node = seed_nodes.get(node_id)
        if node is None:
            continue
        exists = conn.execute(
            "SELECT 1 FROM workflow_nodes WHERE id = ?", (node.id,)
        ).fetchone()
        if not exists:
            _upsert_node_conn(conn, node)

    for from_id, to_id in (
        ("intent-router", "webfetch"),
        ("webfetch", "webfetch-summary"),
        ("intent-router", "yt-fetch"),
        ("yt-fetch", "yt-summary"),
    ):
        edge_exists = conn.execute(
            "SELECT 1 FROM workflow_edges WHERE from_node_id = ? AND to_node_id = ?",
            (from_id, to_id),
        ).fetchone()
        if not edge_exists:
            conn.execute(
                "INSERT INTO workflow_edges (from_node_id, to_node_id) VALUES (?, ?)",
                (from_id, to_id),
            )


def _migrate_ensure_image_analysis_node(conn: sqlite3.Connection) -> None:
    """Idempotent migration: ensure image analysis node and router edge exist."""
    image_node = next((n for n in _SEED_NODES if n.id == "image-analysis"), None)
    if image_node is None:
        return
    exists = conn.execute(
        "SELECT 1 FROM workflow_nodes WHERE id = ?", (image_node.id,)
    ).fetchone()
    if not exists:
        _upsert_node_conn(conn, image_node)

    edge_exists = conn.execute(
        "SELECT 1 FROM workflow_edges WHERE from_node_id = ? AND to_node_id = ?",
        ("intent-router", image_node.id),
    ).fetchone()
    if not edge_exists:
        conn.execute(
            "INSERT INTO workflow_edges (from_node_id, to_node_id) VALUES (?, ?)",
            ("intent-router", image_node.id),
        )


def _migrate_ensure_bose_router(conn: sqlite3.Connection) -> None:
    """Keep the Bose branch scoped to its player and repair the former copied edges."""
    node = next(node for node in _SEED_NODES if node.id == "bose-router")
    if not conn.execute("SELECT 1 FROM workflow_nodes WHERE id = ?", (node.id,)).fetchone():
        _upsert_node_conn(conn, node)
    conn.execute(
        "DELETE FROM workflow_edges WHERE from_node_id = ? AND to_node_id != ?",
        (node.id, "bose-player"),
    )
    conn.execute(
        "DELETE FROM workflow_edges WHERE from_node_id = ? AND to_node_id = ?",
        ("intent-router", "bose-player"),
    )
    conn.execute(
        "UPDATE workflow_nodes SET node_prompt_path = ? WHERE id = ? AND node_prompt_path = ?",
        (node.node_prompt_path, node.id, "nodes/intent-router/node.md"),
    )
    for source, target in [("intent-router", node.id), (node.id, "bose-player")]:
        if not conn.execute(
            "SELECT 1 FROM workflow_edges WHERE from_node_id = ? AND to_node_id = ?", (source, target),
        ).fetchone():
            conn.execute("INSERT INTO workflow_edges (from_node_id, to_node_id) VALUES (?, ?)", (source, target))


def _migrate_ensure_bose_player(conn: sqlite3.Connection) -> None:
    """Make the playback executor available without overwriting node edits."""
    node = next(node for node in _SEED_NODES if node.id == "bose-player")
    if not conn.execute("SELECT 1 FROM workflow_nodes WHERE id = ?", (node.id,)).fetchone():
        _upsert_node_conn(conn, node)


_NO_LLM_NODE_IDS = {"echo", "schedule", "webfetch", "yt-fetch", "bose-player"}


def _migrate_clear_unused_model_names(conn: sqlite3.Connection) -> None:
    """Idempotent migration: clear model_name for nodes that never use LLM."""
    for node_id in _NO_LLM_NODE_IDS:
        conn.execute(
            "UPDATE workflow_nodes SET model_name = '' WHERE id = ? AND model_name != ''",
            (node_id,),
        )


def _migrate_update_finance_description(conn: sqlite3.Connection) -> None:
    """Idempotent migration: align finance node description with current routing intent."""
    finance = next((n for n in _SEED_NODES if n.id == "finance"), None)
    if finance is None:
        return
    conn.execute(
        "UPDATE workflow_nodes SET description = ? WHERE id = ? AND description != ?",
        (finance.description, finance.id, finance.description),
    )


def _seed_nodes_and_edges(conn: sqlite3.Connection) -> None:
    count = conn.execute("SELECT COUNT(*) FROM workflow_nodes").fetchone()[0]
    if count != 0:
        return
    for node in _SEED_NODES:
        _upsert_node_conn(conn, node)
    for from_id, to_id in _SEED_EDGES:
        _upsert_edge_conn(
            conn,
            WorkflowEdge(
                id=0,
                from_node_id=from_id,
                to_node_id=to_id,
            ),
        )


def _row_to_node(row: sqlite3.Row | tuple) -> WorkflowNode:
    return WorkflowNode(
        id=row[0],
        name=row[1],
        description=row[2],
        model_name=row[3] or None,
        start_node=bool(row[4]),
        enabled=bool(row[5]),
        executor_path=row[6],
        pre_hook_path=row[7] or None,
        post_hook_path=row[8] or None,
        node_prompt_path=row[9] or None,
        use_prev_output=bool(row[10]),
        timeout_seconds=int(row[11]),
    )


def load_workflow_graph(db_path: Path) -> WorkflowGraph:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, name, description, model_name, start_node, enabled,
                   executor_path, pre_hook_path, post_hook_path,
                   COALESCE(NULLIF(node_prompt_path, ''), '') AS node_prompt_path,
                   use_prev_output, timeout_seconds
            FROM workflow_nodes
            ORDER BY start_node DESC, id ASC
            """
        ).fetchall()
        edge_rows = conn.execute(
            "SELECT id, from_node_id, to_node_id FROM workflow_edges ORDER BY id ASC"
        ).fetchall()

    nodes = [_row_to_node(row) for row in rows]
    edges = [
        WorkflowEdge(
            id=int(row[0]),
            from_node_id=row[1],
            to_node_id=row[2],
        )
        for row in edge_rows
    ]
    return WorkflowGraph(nodes=nodes, edges=edges)


def list_nodes(db_path: Path) -> list[WorkflowNode]:
    return load_workflow_graph(db_path).nodes


def list_edges(db_path: Path) -> list[WorkflowEdge]:
    return load_workflow_graph(db_path).edges


def get_node(db_path: Path, node_id: str) -> WorkflowNode | None:
    return load_workflow_graph(db_path).node_by_id(node_id)


def upsert_node(db_path: Path, node: WorkflowNode) -> WorkflowNode:
    with sqlite3.connect(db_path) as conn:
        _upsert_node_conn(conn, node)
        conn.commit()
    return node


def _upsert_node_conn(conn: sqlite3.Connection, node: WorkflowNode) -> None:
    if node.start_node:
        conn.execute("UPDATE workflow_nodes SET start_node = 0 WHERE start_node = 1 AND id != ?", (node.id,))
    insert_columns = [
        "id",
        "name",
        "description",
        "model_name",
        "start_node",
        "enabled",
        "executor_path",
        "pre_hook_path",
        "post_hook_path",
        "node_prompt_path",
        "use_prev_output",
        "timeout_seconds",
    ]
    values: list[object] = [
        node.id,
        node.name,
        node.description,
        node.model_name or "",
        1 if node.start_node else 0,
        1 if node.enabled else 0,
        node.executor_path,
        node.pre_hook_path or "",
        node.post_hook_path or "",
        node.node_prompt_path or "",
        1 if node.use_prev_output else 0,
        node.timeout_seconds,
    ]
    update_columns = [column for column in insert_columns if column != "id"]
    conn.execute(
        f"""
        INSERT INTO workflow_nodes ({", ".join(insert_columns)})
        VALUES ({", ".join(["?"] * len(insert_columns))})
        ON CONFLICT(id) DO UPDATE SET
            {", ".join(f"{column} = excluded.{column}" for column in update_columns)}
        """,
        values,
    )


def delete_node(db_path: Path, node_id: str) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM workflow_edges WHERE from_node_id = ? OR to_node_id = ?", (node_id, node_id))
        conn.execute("DELETE FROM workflow_nodes WHERE id = ?", (node_id,))
        conn.commit()


def upsert_edge(db_path: Path, edge: WorkflowEdge) -> WorkflowEdge:
    with sqlite3.connect(db_path) as conn:
        saved = _upsert_edge_conn(conn, edge)
        conn.commit()
        return saved


def _upsert_edge_conn(conn: sqlite3.Connection, edge: WorkflowEdge) -> WorkflowEdge:
    existing = conn.execute(
        """
        SELECT id FROM workflow_edges
        WHERE from_node_id = ? AND to_node_id = ?
        LIMIT 1
        """,
        (edge.from_node_id, edge.to_node_id),
    ).fetchone()
    if existing:
        return WorkflowEdge(
            id=int(existing[0]),
            from_node_id=edge.from_node_id,
            to_node_id=edge.to_node_id,
        )
    cursor = conn.execute(
        """
        INSERT INTO workflow_edges (from_node_id, to_node_id)
        VALUES (?, ?)
        """,
        (edge.from_node_id, edge.to_node_id),
    )
    if cursor.lastrowid is None:
        raise RuntimeError("failed to create workflow edge")
    return WorkflowEdge(
        id=int(cursor.lastrowid),
        from_node_id=edge.from_node_id,
        to_node_id=edge.to_node_id,
    )


def delete_edge(db_path: Path, edge_id: int) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM workflow_edges WHERE id = ?", (edge_id,))
        conn.commit()


def resolve_node_path(repo_root: Path, path: str | Path) -> Path | None:
    """Resolve a path only if its target is below the repository's nodes directory."""
    try:
        root = repo_root.resolve()
        nodes_dir = root / "nodes"
        resolved = (root / path).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if resolved == nodes_dir or not resolved.is_relative_to(nodes_dir):
        return None
    return resolved


def scan_node_hooks(repo_root: Path, node_executor_path: str) -> tuple[str | None, str | None, str | None]:
    executor = resolve_node_path(repo_root, node_executor_path)
    if executor is None or not executor.is_file():
        return None, None, None

    node_dir = (repo_root.resolve() / node_executor_path).parent

    def find_hook(name: str) -> str | None:
        path = resolve_node_path(repo_root, node_dir / name)
        if path is None or not path.is_file():
            return None
        return str(path.relative_to(repo_root.resolve()))

    return (
        find_hook("pre_hook.py"),
        find_hook("run.py"),
        find_hook("post_hook.py"),
    )


def detect_node_hooks(node: WorkflowNode, repo_root: Path) -> dict[str, str | bool | None]:
    scanned_pre, scanned_run, scanned_post = scan_node_hooks(repo_root, node.executor_path)
    effective_pre = node.pre_hook_path or scanned_pre
    effective_run = node.executor_path or scanned_run
    effective_post = node.post_hook_path or scanned_post
    return {
        "has_pre_hook": bool(effective_pre),
        "has_run": bool(effective_run),
        "has_post_hook": bool(effective_post),
        "scanned_pre_hook_path": scanned_pre,
        "scanned_executor_path": scanned_run,
        "scanned_post_hook_path": scanned_post,
        "effective_pre_hook_path": effective_pre,
        "effective_executor_path": effective_run,
        "effective_post_hook_path": effective_post,
    }


def try_pattern_route(node: WorkflowNode, user_msg: str) -> dict | None:
    return None
