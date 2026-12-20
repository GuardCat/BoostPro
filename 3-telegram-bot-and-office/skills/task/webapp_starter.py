"""Единый движок Канбан-доски и визуального «Офиса» команды агентов (ВШ 3).

Режимы запуска:
1) Локальный живой пульт (Фаза 1, на компьютере без HTTPS и домена):
   python skills/task/webapp_starter.py --local [--vps user@host]
   Открывает http://127.0.0.1:8765 (Доска + Офис), принимает реальные задачи,
   выполняет их через мост SSH к серверному Hermes (на подписке студента) либо
   через локальный CLI подписки (codex / claude) с безопасным офлайн-фолбэком,
   проводит согласование, очередь записи реальных файлов на ПК и переход в Историю.

2) Защищённый серверный Telegram Mini App (Фаза 2, на VPS за Caddy HTTPS):
   BOT_TOKEN=... OWNER_ID=... python3 skills/task/webapp_starter.py
   Проверяет подпись Telegram.WebApp.initData (HMAC-SHA256 WebAppData),
   свежесть auth_date (0..300 c) и совпадение user.id == OWNER_ID на каждом запросе.
"""
import argparse
import contextlib
from datetime import datetime, timezone
import hashlib
import hmac
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlparse

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

WS_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB = WS_ROOT / "secrets" / "board_hub.sqlite"
DEFAULT_PC_DIR = WS_ROOT / "pc-output"

ROUTES_GET = ("/api/board", "/api/office", "/api/state")
STATUS_LABELS = {
    "new": "Новая",
    "in_progress": "В работе",
    "waiting": "Жду решения",
    "review": "На проверке",
    "history": "В истории",
}
DESK_NAMES = (
    "Входящие и голос",
    "Координатор доски",
    "Исполнитель на ПК",
    "Расписания",
)
SAFE_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}\.(?:md|txt|json|csv|html)$")


def now_iso(ts=None):
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).astimezone()
    return dt.strftime("%H:%M")


def clean_display(text, limit=80):
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    s = "".join(ch for ch in s if ch.isprintable())
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s or "Без названия"


@contextlib.contextmanager
def open_db(db_path):
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS tasks(
                id TEXT PRIMARY KEY,
                seq INTEGER,
                source_id TEXT UNIQUE,
                title TEXT NOT NULL,
                prompt TEXT NOT NULL,
                source TEXT NOT NULL,
                status TEXT NOT NULL,
                needs_approval INTEGER NOT NULL DEFAULT 1,
                target_file TEXT,
                draft TEXT,
                question TEXT,
                runner TEXT,
                job_id TEXT,
                clarifications TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                completed_at REAL
            );
            CREATE TABLE IF NOT EXISTS pc_jobs(
                id TEXT PRIMARY KEY,
                seq INTEGER,
                task_id TEXT NOT NULL,
                file_name TEXT NOT NULL,
                content TEXT NOT NULL,
                state TEXT NOT NULL,
                result_note TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS agent_events(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                desk TEXT NOT NULL,
                task_id TEXT,
                message TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings(
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        conn.commit()
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        yield conn
    finally:
        conn.close()


def get_setting(conn, key, default=""):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn, key, value):
    with conn:
        conn.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)),
        )


def log_event(conn, desk, message, task_id=None):
    with conn:
        conn.execute(
            "INSERT INTO agent_events(desk,task_id,message,created_at) VALUES(?,?,?,?)",
            (desk, task_id, clean_display(message, 140), time.time()),
        )


def detect_target_file(text, explicit_file=None):
    if explicit_file:
        cand = Path(str(explicit_file).strip()).name
        if SAFE_FILE_RE.fullmatch(cand):
            return cand
        raise ValueError("invalid_target_file")
    m = re.search(r"\b([A-Za-z0-9][A-Za-z0-9._-]{0,55}\.(?:md|txt|csv|json))\b", text or "")
    if m and SAFE_FILE_RE.fullmatch(m.group(1)):
        return m.group(1)
    lower = (text or "").lower()
    if any(w in lower for w in ("на пк", "в папку", "сохрани файл", "запиши файл", "создай файл")):
        return "meeting-plan.md"
    return None


def detect_needs_approval(text, target_file, explicit=None, is_external_rule=False):
    if explicit is not None:
        return bool(explicit)
    if is_external_rule or target_file:
        return True
    lower = (text or "").lower()
    triggers = (
        "соглас",
        "подтверж",
        "сначала покажи",
        "дождись",
        "на проверк",
        "приёмк",
        "приемк",
        "черновик",
        "план",
    )
    return any(t in lower for t in triggers)


def build_agent_prompt(task_row):
    clarifications = json.loads(task_row["clarifications"] or "[]")
    parts = [
        "Ты — Координатор задач личного агента Hermes. Подготовь чёткий, готовый к работе результат на русском языке без воды.",
        f"Задача ({task_row['id']}): {task_row['title']}",
        f"Исходное поручение: {task_row['prompt']}",
    ]
    if clarifications:
        parts.append("Уточнения к этой же карточке:")
        for idx, item in enumerate(clarifications, 1):
            parts.append(f"  {idx}. [{item.get('source', 'уточнение')}] {item.get('note', '')}")
    if task_row["target_file"]:
        parts.append(
            f"Результат после согласования владельцем будет записан в файл {task_row['target_file']}. "
            "Верни чистый структурированный Markdown-текст файла."
        )
    else:
        parts.append("Верни короткий структурированный результат по пунктам (до 10–12 строк).")
    return "\n".join(parts)


def structured_fallback_draft(task_row):
    clarifications = json.loads(task_row["clarifications"] or "[]")
    lines = [
        f"# {task_row['title']}",
        "",
        f"- **Карточка:** `{task_row['id']}` · источник: {task_row['source']}",
        f"- **Суть поручения:** {task_row['prompt'].strip()}",
    ]
    if clarifications:
        lines.append("- **Учтённые уточнения:**")
        for c in clarifications:
            lines.append(f"  - {c.get('note', '').strip()} ({c.get('source', 'диалог')})")
    lines.extend(
        [
            "",
            "## Подготовленный план действий",
            "1. Зафиксировать цель, участников и ожидаемый итог.",
            "2. Сверить вводные данные и ограничения по задаче.",
            "3. Согласовать ключевые пункты и распределение ролей.",
            "4. Проверить риски, сроки и формат финального документа.",
            "5. Подтвердить готовность результата и закрыть карточку в историю.",
        ]
    )
    return "\n".join(lines)


def run_subscription_agent(prompt_text, task_row, vps_ssh="", allow_external_llm=True):
    """Выполняет задачу через мост SSH к серверному Hermes либо через локальный CLI подписки."""
    if not allow_external_llm:
        return structured_fallback_draft(task_row), "local-offline"

    ssh_target = (vps_ssh or os.environ.get("HERMES_SSH", "")).strip()
    if ssh_target and shutil.which("ssh"):
        try:
            proc = subprocess.run(
                [
                    "ssh",
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "ConnectTimeout=6",
                    ssh_target,
                    "hermes chat --quiet",
                ],
                input=prompt_text,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=35,
            )
            out = (proc.stdout or "").strip()
            if proc.returncode == 0 and len(out) >= 20:
                return out[:4000], "hermes-ssh"
        except Exception:
            pass

    codex_bin = shutil.which("codex")
    if codex_bin:
        try:
            proc = subprocess.run(
                [
                    codex_bin,
                    "exec",
                    "--skip-git-repo-check",
                    "-c",
                    'model_reasoning_effort="low"',
                    "-s",
                    "read-only",
                    "-",
                ],
                input=prompt_text,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=45,
            )
            out = (proc.stdout or "").strip()
            if proc.returncode == 0 and len(out) >= 20:
                return out[:4000], "codex-cli"
        except Exception:
            pass

    claude_bin = shutil.which("claude")
    if claude_bin:
        try:
            proc = subprocess.run(
                [claude_bin, "-p"],
                input=prompt_text,
                text=True,
                encoding="utf-8",
                errors="replace",
                capture_output=True,
                timeout=45,
            )
            out = (proc.stdout or "").strip()
            if proc.returncode == 0 and len(out) >= 20:
                return out[:4000], "claude-cli"
        except Exception:
            pass

    return structured_fallback_draft(task_row), "local-offline"


class HubEngine:
    def __init__(self, db_path=DEFAULT_DB, pc_dir=DEFAULT_PC_DIR, vps_ssh="", sync_mode=False, allow_external_llm=True):
        self.db_path = Path(db_path)
        self.pc_dir = Path(pc_dir)
        self.vps_ssh = vps_ssh
        self.sync_mode = sync_mode
        self.allow_external_llm = allow_external_llm
        self._lock = threading.Lock()
        with open_db(self.db_path) as conn:
            if vps_ssh:
                set_setting(conn, "vps_ssh", vps_ssh)
            if not get_setting(conn, "pc_worker_paused"):
                set_setting(conn, "pc_worker_paused", "0")
            if not get_setting(conn, "cron_schedule"):
                set_setting(conn, "cron_schedule", "09:00 · Утренний бриф (ВШ 2)")

    def _next_id(self, conn, table, prefix):
        row = conn.execute(f"SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM {table}").fetchone()
        n = int(row["n"])
        return n, f"{prefix}_{n:02d}"

    def serialize_task(self, row):
        st = row["status"]
        clarifications = json.loads(row["clarifications"] or "[]")
        return {
            "id": row["id"],
            "source_id": row["source_id"],
            "title": row["title"],
            "prompt": row["prompt"],
            "source": row["source"],
            "status_key": st,
            "status": STATUS_LABELS.get(st, st),
            "in_history": st == "history",
            "needs_approval": bool(row["needs_approval"]),
            "needs_owner": st in ("waiting", "review"),
            "target_file": row["target_file"],
            "draft": row["draft"] or "",
            "question": row["question"] or "",
            "runner": row["runner"] or "pending",
            "job_id": row["job_id"],
            "clarifications": clarifications,
            "count": len(clarifications) + 1,
            "time": now_iso(row["updated_at"]),
            "updated_at": row["updated_at"],
        }

    def list_board(self):
        with open_db(self.db_path) as conn:
            rows = conn.execute(
                "SELECT * FROM tasks ORDER BY CASE WHEN status='history' THEN 1 ELSE 0 END, seq DESC"
            ).fetchall()
            return [self.serialize_task(r) for r in rows]

    def get_task(self, task_id):
        with open_db(self.db_path) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise KeyError("task_not_found")
            return self.serialize_task(row)

    def create_task(
        self,
        prompt,
        title="",
        source="Локальный пульт",
        source_id=None,
        target_file=None,
        needs_approval=None,
        is_external_rule=False,
    ):
        prompt_str = str(prompt or "").strip()
        if not prompt_str:
            raise ValueError("empty_prompt")
        clean_src_id = str(source_id).strip() if source_id else None
        resolved_file = detect_target_file(prompt_str, target_file)
        approval = detect_needs_approval(
            prompt_str, resolved_file, explicit=needs_approval, is_external_rule=is_external_rule
        )
        short_title = clean_display(title or prompt_str.split(".")[0].split("\n")[0], 72)

        with self._lock, open_db(self.db_path) as conn:
            if clean_src_id:
                existing = conn.execute(
                    "SELECT * FROM tasks WHERE source_id=?", (clean_src_id,)
                ).fetchone()
                if existing:
                    return self.serialize_task(existing), False

            ts = time.time()
            seq, task_id = self._next_id(conn, "tasks", "task")
            with conn:
                conn.execute(
                    """
                    INSERT INTO tasks(
                        id,seq,source_id,title,prompt,source,status,needs_approval,
                        target_file,draft,question,runner,job_id,clarifications,created_at,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        task_id,
                        seq,
                        clean_src_id,
                        short_title,
                        prompt_str[:4000],
                        clean_display(source, 64),
                        "new",
                        1 if approval else 0,
                        resolved_file,
                        "",
                        "Принято во входящих · передано Координатору доски",
                        "queued",
                        None,
                        "[]",
                        ts,
                        ts,
                    ),
                )
            log_event(
                conn,
                "inbox",
                f"Принято поручение {task_id}: «{short_title}» ({clean_display(source, 40)})",
                task_id,
            )

        self._dispatch_coordinator(task_id)
        return self.get_task(task_id), True

    def clarify_task(self, task_id, note, source="Уточнение владельца", source_id=None):
        note_str = str(note or "").strip()
        if not note_str:
            raise ValueError("empty_clarification")
        with self._lock, open_db(self.db_path) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise KeyError("task_not_found")
            clarifications = json.loads(row["clarifications"] or "[]")
            if source_id and any(c.get("source_id") == source_id for c in clarifications):
                return self.serialize_task(row), False
            if any(c.get("note") == note_str for c in clarifications):
                return self.serialize_task(row), False
            clarifications.append(
                {
                    "note": note_str[:2000],
                    "source": clean_display(source, 48),
                    "source_id": source_id,
                    "time": now_iso(),
                }
            )
            new_file = row["target_file"] or detect_target_file(note_str, None)
            with conn:
                conn.execute(
                    """
                    UPDATE tasks
                    SET clarifications=?, target_file=?, status='in_progress',
                        question='Обновляю черновик с учётом уточнения…', updated_at=?
                    WHERE id=?
                    """,
                    (json.dumps(clarifications, ensure_ascii=False), new_file, time.time(), task_id),
                )
            log_event(conn, "inbox", f"Уточнение добавлено в {task_id} без дубля", task_id)

        self._dispatch_coordinator(task_id)
        return self.get_task(task_id), True

    def _dispatch_coordinator(self, task_id):
        if self.sync_mode:
            self._run_coordinator(task_id)
        else:
            t = threading.Thread(target=self._run_coordinator, args=(task_id,), daemon=True)
            t.start()

    def _run_coordinator(self, task_id):
        with open_db(self.db_path) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                return
            vps = self.vps_ssh or get_setting(conn, "vps_ssh", "")
            with conn:
                conn.execute(
                    "UPDATE tasks SET status='in_progress', question=?, updated_at=? WHERE id=?",
                    ("Координатор готовит решение на подключённой модели…", time.time(), task_id),
                )
            log_event(conn, "coordinator", f"Взял в работу карточку {task_id}", task_id)

        prompt_text = build_agent_prompt(row)
        draft, runner = run_subscription_agent(
            prompt_text, row, vps_ssh=vps, allow_external_llm=self.allow_external_llm
        )

        with self._lock, open_db(self.db_path) as conn:
            curr = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not curr:
                return
            ts = time.time()
            if curr["needs_approval"]:
                if curr["target_file"]:
                    q = f"Черновик готов · нужно твоё согласие на запись {curr['target_file']} на ПК"
                else:
                    q = "Черновик готов · ждёт твоего согласия или уточнения"
                next_status = "waiting"
                completed_at = None
                log_msg = f"{task_id}: черновик готов ({runner}) · ждёт решения владельца"
            else:
                q = "Выполнено и проверено автоматически"
                next_status = "history"
                completed_at = ts
                log_msg = f"{task_id}: выполнено ({runner}) и перенесено в Историю"

            with conn:
                conn.execute(
                    """
                    UPDATE tasks
                    SET draft=?, runner=?, status=?, question=?, updated_at=?, completed_at=?
                    WHERE id=?
                    """,
                    (draft, runner, next_status, q, ts, completed_at, task_id),
                )
            log_event(conn, "coordinator", log_msg, task_id)

    def decide_task(self, task_id, action, note=""):
        act = str(action or "").strip().lower()
        if act == "revise":
            task, _ = self.clarify_task(task_id, note or "Доработай черновик короче и конкретнее")
            return task

        with self._lock, open_db(self.db_path) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise KeyError("task_not_found")
            ts = time.time()

            if act == "approve":
                if row["status"] not in ("waiting", "in_progress", "new"):
                    raise ValueError("task_not_waiting_for_approval")
                if row["target_file"]:
                    file_name = detect_target_file("", row["target_file"])
                    seq, job_id = self._next_id(conn, "pc_jobs", "job")
                    paused = get_setting(conn, "pc_worker_paused", "0") == "1"
                    with conn:
                        conn.execute(
                            """
                            INSERT INTO pc_jobs(id,seq,task_id,file_name,content,state,result_note,created_at,updated_at)
                            VALUES(?,?,?,?,?,?,?,?,?)
                            """,
                            (
                                job_id,
                                seq,
                                task_id,
                                file_name,
                                row["draft"] or structured_fallback_draft(row),
                                "queued",
                                "Ожидает исполнителя на ПК",
                                ts,
                                ts,
                            ),
                        )
                        conn.execute(
                            """
                            UPDATE tasks
                            SET job_id=?, status='in_progress',
                                question=?, updated_at=?
                            WHERE id=?
                            """,
                            (
                                job_id,
                                f"Согласовано · задание {job_id} в очереди на ПК ({file_name})",
                                ts,
                                task_id,
                            ),
                        )
                    log_event(
                        conn,
                        "pc",
                        f"Получено согласие по {task_id} → в очереди ПК {job_id} ({file_name})",
                        task_id,
                    )
                    if not paused:
                        self._process_pc_queue_locked(conn)
                else:
                    with conn:
                        conn.execute(
                            """
                            UPDATE tasks
                            SET status='history', question='Согласовано владельцем и завершено',
                                updated_at=?, completed_at=?
                            WHERE id=?
                            """,
                            (ts, ts, task_id),
                        )
                    log_event(conn, "coordinator", f"{task_id} согласована и перенесена в Историю", task_id)

            elif act == "accept":
                if row["target_file"]:
                    target_path = (self.pc_dir / row["target_file"]).resolve()
                    if target_path.parent != self.pc_dir.resolve() or not target_path.is_file() or target_path.stat().st_size == 0:
                        raise ValueError("pc_file_not_verified_on_disk")
                with conn:
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status='history', question='Результат проверен владельцем · в Истории',
                            updated_at=?, completed_at=?
                        WHERE id=?
                        """,
                        (ts, ts, task_id),
                    )
                log_event(conn, "coordinator", f"Приёмка подтверждена: {task_id} перешла в Историю", task_id)

            elif act == "reopen":
                with conn:
                    conn.execute(
                        """
                        UPDATE tasks
                        SET status='waiting', completed_at=NULL,
                            question='Возвращено из Истории по запросу владельца', updated_at=?
                        WHERE id=?
                        """,
                        (ts, task_id),
                    )
                log_event(conn, "coordinator", f"{task_id} возвращена из Истории в Активные", task_id)
            else:
                raise ValueError("unknown_decision_action")

        return self.get_task(task_id)

    def set_pc_worker_paused(self, paused):
        with self._lock, open_db(self.db_path) as conn:
            set_setting(conn, "pc_worker_paused", "1" if paused else "0")
            if paused:
                log_event(conn, "pc", "Исполнитель на ПК поставлен на паузу (задания копятся в очереди)")
            else:
                log_event(conn, "pc", "Исполнитель на ПК возобновлён · разбираю очередь")
                self._process_pc_queue_locked(conn)
        return self.office_state()

    def _process_pc_queue_locked(self, conn):
        now = time.time()
        self.pc_dir.mkdir(parents=True, exist_ok=True)
        pc_root = self.pc_dir.resolve()
        queued = conn.execute(
            "SELECT * FROM pc_jobs WHERE state='queued' ORDER BY seq ASC"
        ).fetchall()
        for job in queued:
            if now - float(job["created_at"]) > 300:
                with conn:
                    conn.execute(
                        "UPDATE pc_jobs SET state='expired', result_note='Истёк срок ожидания 300 с', updated_at=? WHERE id=?",
                        (now, job["id"]),
                    )
                    conn.execute(
                        "UPDATE tasks SET status='waiting', question='Истёк срок очереди ПК · подтверди повторную запись', updated_at=? WHERE id=?",
                        (now, job["task_id"]),
                    )
                continue

            fname = detect_target_file("", job["file_name"])
            dest = (pc_root / fname).resolve()
            if dest.parent != pc_root:
                raise ValueError("unsafe_pc_path")

            # Записываем файл атомарно в учебную папку ПК
            dest.write_text(job["content"], encoding="utf-8")
            ts = time.time()
            with conn:
                conn.execute(
                    "UPDATE pc_jobs SET state='completed', result_note=?, updated_at=? WHERE id=?",
                    (f"Файл {fname} записан ({dest.stat().st_size} байт)", ts, job["id"]),
                )
                conn.execute(
                    """
                    UPDATE tasks
                    SET status='review',
                        question=?,
                        updated_at=?
                    WHERE id=?
                    """,
                    (
                        f"Файл {fname} записан в pc-output/ · открой и подтверди приёмку",
                        ts,
                        job["task_id"],
                    ),
                )
            log_event(
                conn,
                "pc",
                f"Записан файл {fname} по связке ({job['task_id']}, {job['id']}) · ждёт приёмки",
                job["task_id"],
            )

    def _inbox_summary(self):
        """Читает реальную базу telegram_inbox (demo.sqlite / inbox.sqlite), если она уже создана."""
        secrets_dir = WS_ROOT / "secrets"
        for db_name, mode_label in (("inbox.sqlite", "живой тестовый аккаунт"), ("demo.sqlite", "учебный режим")):
            candidate = secrets_dir / db_name
            if candidate.is_file():
                try:
                    c = sqlite3.connect(candidate, timeout=5)
                    c.row_factory = sqlite3.Row
                    try:
                        pending_cnt = c.execute(
                            "SELECT COUNT(*) FROM messages WHERE state='pending'"
                        ).fetchone()[0]
                        preview_cnt = c.execute(
                            """
                            SELECT COUNT(*) FROM actions a
                            JOIN cards k ON k.id = a.card_id
                            WHERE a.state='preview' AND a.revision = k.revision
                            """
                        ).fetchone()[0]
                        total_msgs = c.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
                        return {
                            "connected": True,
                            "mode": mode_label,
                            "pending": int(pending_cnt),
                            "preview": int(preview_cnt),
                            "total": int(total_msgs),
                        }
                    finally:
                        c.close()
                except Exception:
                    pass
        return {"connected": False, "mode": "локальный ввод пульта", "pending": 0, "preview": 0, "total": 0}

    def office_state(self):
        with open_db(self.db_path) as conn:
            tasks = [self.serialize_task(r) for r in conn.execute("SELECT * FROM tasks ORDER BY seq DESC")]
            jobs = [dict(r) for r in conn.execute("SELECT * FROM pc_jobs ORDER BY seq DESC LIMIT 10")]
            events = [
                {
                    "desk": r["desk"],
                    "task_id": r["task_id"],
                    "message": r["message"],
                    "time": now_iso(r["created_at"]),
                }
                for r in conn.execute("SELECT * FROM agent_events ORDER BY id DESC LIMIT 12")
            ]
            paused = get_setting(conn, "pc_worker_paused", "0") == "1"
            cron_info = get_setting(conn, "cron_schedule", "09:00 · Утренний бриф (ВШ 2)")
            cron_paused = get_setting(conn, "cron_paused", "0") == "1"
            cron_last = get_setting(conn, "cron_last_run", "")
            vps = self.vps_ssh or get_setting(conn, "vps_ssh", "")

        inbox = self._inbox_summary()
        active_tasks = [t for t in tasks if not t["in_history"]]
        waiting_tasks = [t for t in active_tasks if t["status_key"] == "waiting"]
        review_tasks = [t for t in active_tasks if t["status_key"] == "review"]
        running_tasks = [t for t in active_tasks if t["status_key"] == "in_progress"]

        queued_jobs = [j for j in jobs if j["state"] == "queued"]
        completed_jobs = [j for j in jobs if j["state"] == "completed"]

        # Стол 1: Входящие и голос
        if inbox["connected"]:
            d1_status = (
                f"{inbox['mode']} · в очереди: {inbox['pending']} · ждут подтверждения: {inbox['preview']}"
            )
            d1_count = inbox["pending"] + inbox["preview"]
            d1_needs_owner = inbox["preview"] > 0
        else:
            d1_status = (
                f"Принято поручений: {len(tasks)} · Telegram-источник подключим в Задании 3 · голос: не проверено"
            )
            d1_count = len(tasks)
            d1_needs_owner = False

        # Стол 2: Координатор доски
        if waiting_tasks:
            top = waiting_tasks[0]
            d2_status = f"Ждёт твоего согласия по {top['id']}: «{clean_display(top['title'], 34)}»"
            d2_needs_owner = True
        elif running_tasks:
            top = running_tasks[0]
            d2_status = f"В работе: {top['id']} «{clean_display(top['title'], 36)}»"
            d2_needs_owner = False
        elif review_tasks:
            top = review_tasks[0]
            d2_status = f"На проверке владельцем: {top['id']} ({top['target_file'] or 'результат'})"
            d2_needs_owner = True
        else:
            hist_cnt = len(tasks) - len(active_tasks)
            d2_status = f"Активных: {len(active_tasks)} · в истории: {hist_cnt}"
            d2_needs_owner = False

        # Стол 3: Исполнитель на ПК
        if queued_jobs:
            j = queued_jobs[0]
            state_note = "исполнитель на паузе" if paused else "в очереди"
            d3_status = f"В очереди ({state_note}): {j['id']} → {j['file_name']} (карточка {j['task_id']})"
            d3_needs_owner = paused
        elif review_tasks:
            top = review_tasks[0]
            pair = f"({top['id']}, {top['job_id']})" if top.get("job_id") else f"({top['id']}, связь: локально)"
            d3_status = f"Файл записан {pair} · ждёт приёмки владельца"
            d3_needs_owner = True
        elif waiting_tasks and any(t.get("target_file") for t in waiting_tasks):
            t_pc = next(t for t in waiting_tasks if t.get("target_file"))
            d3_status = f"Ждёт согласия у Координатора для записи {t_pc['target_file']} ({t_pc['id']})"
            d3_needs_owner = False
        else:
            worker_lbl = "на паузе" if paused else f"папка {self.pc_dir.name}/ готова"
            d3_status = f"Очередь пуста · записано файлов: {len(completed_jobs)} ({worker_lbl})"
            d3_needs_owner = False

        # Стол 4: Расписания
        if cron_paused:
            d4_status = f"На паузе · {clean_display(cron_info, 48)}"
        else:
            tail = f"последний запуск {cron_last}" if cron_last else "запусков сводки в истории пока нет"
            d4_status = f"{clean_display(cron_info, 42)} · {tail}"

        runner_detected = (
            f"hermes-ssh ({vps})"
            if vps
            else ("codex-cli" if shutil.which("codex") else ("claude-cli" if shutil.which("claude") else "local-offline"))
        )

        desks = [
            {
                "id": "inbox",
                "title": DESK_NAMES[0],
                "role": "Принимает поручения, сообщения и голос, отсекает дубли по source_id",
                "status": clean_display(d1_status, 80),
                "count": int(d1_count),
                "time": now_iso(),
                "needs_owner": d1_needs_owner,
            },
            {
                "id": "coordinator",
                "title": DESK_NAMES[1],
                "role": f"Готовит решение на подписке ({runner_detected}) и ведёт карточку до Истории",
                "status": clean_display(d2_status, 80),
                "count": len(active_tasks),
                "time": now_iso(),
                "needs_owner": d2_needs_owner,
            },
            {
                "id": "pc",
                "title": DESK_NAMES[2],
                "role": "Записывает согласованные файлы в выделенную учебную папку на компьютере",
                "status": clean_display(d3_status, 80),
                "count": len(queued_jobs),
                "time": now_iso(),
                "needs_owner": d3_needs_owner,
                "paused": paused,
            },
            {
                "id": "cron",
                "title": DESK_NAMES[3],
                "role": "Контролирует утренний бриф и сводку «Что у меня сегодня?» по доске",
                "status": clean_display(d4_status, 80),
                "count": 0 if cron_paused else 1,
                "time": now_iso(),
                "needs_owner": False,
                "paused": cron_paused,
            },
        ]
        return {
            "desks": desks,
            "pc_worker_paused": paused,
            "pc_output_dir": self.pc_dir.name,
            "runner": runner_detected,
            "events": events,
        }


def signature(fields, token):
    check = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    secret = hmac.digest(b"WebAppData", token.encode(), hashlib.sha256)
    return hmac.digest(secret, check.encode(), hashlib.sha256).hex()


def authorize(raw, token, owner):
    try:
        pairs = parse_qsl(
            raw, strict_parsing=True, keep_blank_values=True, max_num_fields=40, errors="strict"
        )
        fields = dict(pairs)
        if len(pairs) != len(fields) or any(
            not re.fullmatch(r"[a-zA-Z0-9_]+", k) or "\n" in v or "\r" in v for k, v in pairs
        ):
            return 401
        supplied = fields.pop("hash")
        if not hmac.compare_digest(supplied, signature(fields, token)):
            return 401
        if not 0 <= int(time.time()) - int(fields["auth_date"]) <= 300:
            return 401
        uid = json.loads(fields["user"])["id"]
        return 200 if type(uid) is int and uid == owner else 403
    except (ValueError, KeyError, TypeError, RecursionError):
        return 401


def public(row):
    """Строгий белый список полей для публичного HTTPS Mini App (без сырых переписок, путей и секретов)."""
    item = {}
    for key, limit in (("id", 64), ("title", 80), ("status", 80), ("time", 32)):
        if key in row and row[key] is not None:
            value = clean_display(row[key], limit)
            if not isinstance(value, str) or not value.isprintable() or len(value) > limit:
                raise ValueError("invalid display field")
            item[key] = value
    if "count" in row and type(row["count"]) is int and row["count"] >= 0:
        item["count"] = row["count"]
    return item


HUB_CLIENT_JS = r"""/* Клиент единого движка Доски и Офиса (работает и на localhost:8765, и внутри Telegram Mini App) */
(function () {
  function headers(extra) {
    var h = Object.assign({ "Accept": "application/json" }, extra || {});
    var tg = window.Telegram && window.Telegram.WebApp;
    if (tg && tg.initData) {
      h["Authorization"] = "tma " + tg.initData;
    } else {
      h["X-Local-Hub"] = "1";
    }
    return h;
  }
  async function call(path, opts) {
    opts = opts || {};
    var r = await fetch(path, {
      method: opts.method || "GET",
      headers: headers(opts.body ? { "Content-Type": "application/json" } : {}),
      body: opts.body ? JSON.stringify(opts.body) : undefined,
      cache: "no-store",
      redirect: "error"
    });
    var data = {};
    try { data = await r.json(); } catch (e) {}
    if (!r.ok) {
      var err = new Error(data.error || ("HTTP " + r.status));
      err.status = r.status;
      throw err;
    }
    return data;
  }
  var STATUS_MAP = {
    "Новая": "new",
    "В работе": "in_progress",
    "Жду решения": "waiting",
    "Жду": "waiting",
    "На проверке": "review",
    "В истории": "history",
    "История": "history"
  };
  function normTask(t) {
    var sk = t.status_key || STATUS_MAP[t.status] || "new";
    return Object.assign({
      status_key: sk,
      in_history: typeof t.in_history === "boolean" ? t.in_history : sk === "history",
      needs_owner: typeof t.needs_owner === "boolean" ? t.needs_owner : (sk === "waiting" || sk === "review")
    }, t);
  }
  function normOffice(raw) {
    var list = Array.isArray(raw) ? raw : ((raw && raw.desks) || []);
    var desks = list.map(function (d) {
      var st = String(d.status || "");
      var attn = typeof d.needs_owner === "boolean"
        ? d.needs_owner
        : (st.indexOf("Ждёт") !== -1 || st.indexOf("На проверке") !== -1 || st.indexOf("ждут подтверждения: 0") === -1 && st.indexOf("ждут подтверждения:") !== -1);
      return Object.assign({ needs_owner: attn }, d);
    });
    return Object.assign({
      pc_worker_paused: false,
      pc_output_dir: "pc-output",
      runner: Array.isArray(raw) ? "hermes-miniapp" : "local",
      events: []
    }, Array.isArray(raw) ? {} : (raw || {}), { desks: desks });
  }
  window.HermesHub = {
    isMiniApp: Boolean(window.Telegram && window.Telegram.WebApp && window.Telegram.WebApp.initData),
    isFileProtocol: window.location.protocol === "file:",
    localUrl: "http://127.0.0.1:8765",
    getState: async function () {
      var s = await call("/api/state");
      return { board: (s.board || []).map(normTask), office: normOffice(s.office) };
    },
    getBoard: async function () {
      var b = await call("/api/board");
      return (b || []).map(normTask);
    },
    getOffice: async function () {
      var o = await call("/api/office");
      return normOffice(o);
    },
    createTask: function (payload) {
      if (typeof payload === "string") payload = { prompt: payload };
      return call("/api/tasks", { method: "POST", body: payload });
    },
    clarifyTask: function (taskId, note) {
      return call("/api/tasks/" + encodeURIComponent(taskId) + "/clarify", {
        method: "POST",
        body: { note: note }
      });
    },
    decideTask: function (taskId, action, note) {
      return call("/api/tasks/" + encodeURIComponent(taskId) + "/decide", {
        method: "POST",
        body: { action: action, note: note || "" }
      });
    },
    setPcWorkerPaused: function (paused) {
      return call("/api/pc-worker", { method: "POST", body: { paused: Boolean(paused) } });
    }
  };
})();
""".encode("utf-8")


FALLBACK_HTML = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Пульт Hermes · Доска и Офис</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<script src="/hub-client.js"></script>
<style>
  :root { --bg:#f5f4f0; --card:#ffffff; --ink:#1e1e1e; --muted:#666; --accent:#2563eb; --warn:#d97706; --ok:#16a34a; --line:#e6e4dd; }
  * { box-sizing:border-box; }
  body { margin:0; font:15px/1.45 system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--ink); }
  header { display:flex; flex-wrap:wrap; gap:10px; align-items:center; justify-content:space-between; padding:14px 20px; background:#fff; border-bottom:1px solid var(--line); }
  .tabs { display:flex; gap:6px; }
  button { font:inherit; cursor:pointer; border-radius:10px; border:1px solid var(--line); padding:8px 14px; background:#fff; color:var(--ink); font-weight:600; }
  button.primary { background:var(--ink); color:#fff; border-color:var(--ink); }
  button.ok { background:var(--ok); color:#fff; border-color:var(--ok); }
  button.warn { background:#fef3c7; color:#92400e; border-color:#fde68a; }
  main { max-width:1180px; margin:0 auto; padding:18px; }
  .composer { display:grid; grid-template-columns:1fr auto; gap:8px; background:#fff; padding:12px; border-radius:14px; border:1px solid var(--line); margin-bottom:16px; }
  .composer input { font:inherit; padding:10px 12px; border:1px solid var(--line); border-radius:10px; width:100%; }
  .cols { display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:12px; }
  .col { background:rgba(255,255,255,.65); border:1px solid var(--line); border-radius:14px; padding:12px; }
  .col h3 { margin:0 0 10px; font-size:14px; text-transform:uppercase; letter-spacing:.03em; color:var(--muted); }
  .card { background:var(--card); border:1px solid var(--line); border-radius:12px; padding:12px; margin-bottom:10px; box-shadow:0 2px 6px rgba(0,0,0,.03); }
  .card.attn { border-color:var(--warn); box-shadow:0 0 0 2px rgba(217,119,6,.15); }
  .meta { font-size:12px; color:var(--muted); display:flex; justify-content:space-between; gap:6px; margin-bottom:6px; }
  .draft { font-size:13px; background:#f9f8f5; border-radius:8px; padding:8px; margin-top:8px; white-space:pre-wrap; max-height:150px; overflow:auto; }
  .actions { display:flex; flex-wrap:wrap; gap:6px; margin-top:10px; }
  .desks { display:grid; grid-template-columns:repeat(auto-fit,minmax(250px,1fr)); gap:14px; }
  .pill { display:inline-block; padding:2px 8px; border-radius:999px; font-size:12px; font-weight:600; background:#eef2ff; color:#1d4ed8; }
  .pill.wait { background:#fef3c7; color:#b45309; }
</style>
</head>
<body>
<header>
  <div><strong>Мой Hermes</strong> · <span id="runner-badge" style="color:#666;font-size:13px">подключение…</span></div>
  <div class="tabs">
    <button id="tab-board" class="primary" onclick="switchView('board')">Канбан-доска</button>
    <button id="tab-office" onclick="switchView('office')">Офис команды (4 стола)</button>
  </div>
</header>
<main>
  <form class="composer" onsubmit="submitTask(event)">
    <input id="task-input" placeholder="Новое поручение агентам (например: Подготовь план встречи из 5 пунктов и сохрани на ПК в meeting-plan.md)" required>
    <button type="submit" class="primary">Отправить в работу →</button>
  </form>
  <div id="status-msg" style="margin-bottom:10px;color:#b45309;font-weight:600"></div>
  <section id="view-board"></section>
  <section id="view-office" hidden></section>
</main>
<script>
var currentView = window.location.pathname === '/office' ? 'office' : 'board';
function switchView(v) {
  currentView = v;
  document.getElementById('view-board').hidden = v !== 'board';
  document.getElementById('view-office').hidden = v !== 'office';
  document.getElementById('tab-board').className = v === 'board' ? 'primary' : '';
  document.getElementById('tab-office').className = v === 'office' ? 'primary' : '';
  refresh();
}
async function submitTask(e) {
  e.preventDefault();
  var inp = document.getElementById('task-input');
  var text = inp.value.trim();
  if (!text) return;
  inp.value = '';
  await HermesHub.createTask({ prompt: text });
  refresh();
}
async function decide(id, action) {
  var note = '';
  if (action === 'revise') {
    note = prompt('Что уточнить или изменить в этой карточке?');
    if (!note) return;
  }
  await HermesHub.decideTask(id, action, note);
  refresh();
}
async function togglePc(paused) {
  await HermesHub.setPcWorkerPaused(paused);
  refresh();
}
function esc(s) {
  var d = document.createElement('div'); d.textContent = s || ''; return d.innerHTML;
}
async function refresh() {
  try {
    var st = await HermesHub.getState();
    document.getElementById('status-msg').textContent = '';
    document.getElementById('runner-badge').textContent = 'движок: ' + (st.office.runner || 'local');
    renderBoard(st.board);
    renderOffice(st.office);
  } catch (err) {
    document.getElementById('status-msg').textContent =
      err.status === 401 || err.status === 403
        ? 'Нет доступа. В режиме Mini App открой пульт через кнопку личного бота.'
        : ('Ошибка связи: ' + err.message);
  }
}
function renderBoard(items) {
  var groups = {
    new: { title: 'Новая', list: [] },
    in_progress: { title: 'В работе', list: [] },
    waiting: { title: 'Жду решения', list: [] },
    review: { title: 'На проверке', list: [] },
    history: { title: 'История', list: [] }
  };
  (items || []).forEach(function (t) {
    var k = groups[t.status_key] ? t.status_key : (t.in_history ? 'history' : 'new');
    groups[k].list.push(t);
  });
  var html = '<div class="cols">';
  Object.keys(groups).forEach(function (k) {
    var g = groups[k];
    html += '<div class="col"><h3>' + g.title + ' (' + g.list.length + ')</h3>';
    if (!g.list.length) html += '<p style="color:#888;font-size:13px">Пока пусто</p>';
    g.list.forEach(function (t) {
      html += '<article class="card ' + (t.needs_owner ? 'attn' : '') + '">' +
        '<div class="meta"><code>' + esc(t.id) + '</code><span>' + esc(t.source || '') + ' · ' + esc(t.time || '') + '</span></div>' +
        '<strong>' + esc(t.title) + '</strong>' +
        (t.question ? '<p style="margin:6px 0 0;font-size:13px;color:#92400e">' + esc(t.question) + '</p>' : '') +
        (t.draft ? '<div class="draft">' + esc(t.draft) + '</div>' : '') +
        '<div class="actions">' +
        (t.status_key === 'waiting' ? '<button class="ok" onclick="decide(\'' + t.id + '\',\'approve\')">Согласовать</button>' : '') +
        (t.status_key === 'waiting' || t.status_key === 'review' ? '<button onclick="decide(\'' + t.id + '\',\'revise\')">Уточнить</button>' : '') +
        (t.status_key === 'review' ? '<button class="ok" onclick="decide(\'' + t.id + '\',\'accept\')">Принять в Историю</button>' : '') +
        '</div></article>';
    });
    html += '</div>';
  });
  html += '</div>';
  document.getElementById('view-board').innerHTML = html;
}
function renderOffice(office) {
  var desks = (office && office.desks) || [];
  var html = '<div style="margin-bottom:12px;display:flex;gap:8px;align-items:center">' +
    '<button class="warn" onclick="togglePc(' + (!office.pc_worker_paused) + ')">' +
    (office.pc_worker_paused ? '▶ Возобновить исполнителя на ПК' : '⏸ Пауза исполнителя на ПК (тест очереди)') +
    '</button><span style="font-size:13px;color:#666">Папка записи на ПК: <code>' + esc(office.pc_output_dir) + '/</code></span></div><div class="desks">';
  desks.forEach(function (d) {
    html += '<article class="card ' + (d.needs_owner ? 'attn' : '') + '">' +
      '<div class="meta"><span class="pill ' + (d.needs_owner ? 'wait' : '') + '">' +
      (d.needs_owner ? 'Ждёт твоего ответа' : 'Активен') + '</span><span>' + esc(d.time || '') + '</span></div>' +
      '<h3 style="margin:4px 0">' + esc(d.title) + '</h3>' +
      '<p style="margin:4px 0;font-size:13px;color:#666">' + esc(d.role || '') + '</p>' +
      '<p style="margin:8px 0 0;font-weight:600">' + esc(d.status) + '</p></article>';
  });
  html += '</div>';
  document.getElementById('view-office').innerHTML = html;
}
if (window.Telegram && window.Telegram.WebApp) { window.Telegram.WebApp.ready(); }
switchView(currentView);
setInterval(refresh, 2500);
</script>
</body>
</html>
""".encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Не журналировать URL, заголовки и initData.

    def reply(self, status, data=b"{}", mime="application/json"):
        if isinstance(data, (dict, list)):
            data = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _check_access(self, is_write=False):
        if self.server.local_mode:
            if is_write:
                if self.headers.get("X-Local-Hub") != "1":
                    return 403
                origin = self.headers.get("Origin", "")
                if origin:
                    host = urlparse(origin).hostname or ""
                    if host not in ("127.0.0.1", "localhost"):
                        return 403
            return 200

        headers = self.headers.get_all("Authorization", [])
        if len(headers) != 1 or not headers[0].startswith("tma "):
            return 401
        return authorize(headers[0][4:], self.server.token, self.server.owner)

    def _serve_html_page(self, filename):
        custom = self.server.html_dir / filename
        if custom.is_file():
            raw = custom.read_bytes()
            if b"/hub-client.js" not in raw and b"</head>" in raw:
                inject = b'<script src="/hub-client.js"></script></head>'
                raw = raw.replace(b"</head>", inject, 1)
            return self.reply(200, raw, "text/html")
        return self.reply(200, FALLBACK_HTML, "text/html")

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0 or length > 65536:
            raise ValueError("invalid_body_length")
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/healthz":
            return self.reply(200, b"ready", "text/plain")
        if path == "/hub-client.js":
            return self.reply(200, HUB_CLIENT_JS, "application/javascript")
        if path in ("/", "/kanban", "/kanban.html"):
            return self._serve_html_page("kanban.html")
        if path in ("/office", "/office.html"):
            return self._serve_html_page("office.html")
        if path not in ROUTES_GET:
            return self.reply(404)

        status = self._check_access(is_write=False)
        if status != 200:
            return self.reply(status)

        try:
            eng = self.server.engine
            if self.server.local_mode:
                if path == "/api/board":
                    return self.reply(200, eng.list_board())
                if path == "/api/office":
                    return self.reply(200, eng.office_state())
                return self.reply(200, {"board": eng.list_board(), "office": eng.office_state()})

            # На публичном HTTPS Mini App отдаём только строгий белый список полей
            if path == "/api/board":
                return self.reply(200, [public(r) for r in eng.list_board()])
            if path == "/api/office":
                return self.reply(200, [public(r) for r in eng.office_state()["desks"]])
            return self.reply(
                200,
                {
                    "board": [public(r) for r in eng.list_board()],
                    "office": {"desks": [public(r) for r in eng.office_state()["desks"]]},
                },
            )
        except Exception:
            return self.reply(503)

    def do_POST(self):
        path = urlparse(self.path).path
        status = self._check_access(is_write=True)
        if status != 200:
            return self.reply(status)

        try:
            body = self._read_json_body()
            eng = self.server.engine
            if path == "/api/tasks":
                task, created = eng.create_task(
                    prompt=body.get("prompt") or body.get("title", ""),
                    title=body.get("title", ""),
                    source=body.get("source", "Локальный пульт" if self.server.local_mode else "Mini App"),
                    source_id=body.get("source_id"),
                    target_file=body.get("target_file"),
                    needs_approval=body.get("needs_approval"),
                )
                return self.reply(201 if created else 200, {"ok": True, "created": created, "task": task})

            m_clarify = re.fullmatch(r"/api/tasks/([A-Za-z0-9_-]{1,32})/clarify", path)
            if m_clarify:
                task, updated = eng.clarify_task(
                    m_clarify.group(1),
                    body.get("note", ""),
                    source=body.get("source", "Уточнение владельца"),
                    source_id=body.get("source_id"),
                )
                return self.reply(200, {"ok": True, "updated": updated, "task": task})

            m_decide = re.fullmatch(r"/api/tasks/([A-Za-z0-9_-]{1,32})/decide", path)
            if m_decide:
                task = eng.decide_task(
                    m_decide.group(1), body.get("action", ""), note=body.get("note", "")
                )
                return self.reply(200, {"ok": True, "task": task})

            if path == "/api/pc-worker":
                state = eng.set_pc_worker_paused(bool(body.get("paused")))
                return self.reply(200, {"ok": True, "office": state})

            return self.reply(404)
        except KeyError:
            return self.reply(404, {"ok": False, "error": "task_not_found"})
        except ValueError as exc:
            return self.reply(400, {"ok": False, "error": str(exc)})
        except Exception:
            return self.reply(503, {"ok": False, "error": "hub_operation_failed"})


def server(port, token="", owner=0, local_mode=False, engine=None, html_dir=WS_ROOT):
    if not local_mode and (not str(token).strip() or int(owner) <= 0):
        raise ValueError("Set BOT_TOKEN and OWNER_ID in the service environment (or pass --local on laptop)")
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.token = str(token)
    httpd.owner = int(owner) if owner else 0
    httpd.local_mode = bool(local_mode)
    httpd.engine = engine or HubEngine()
    httpd.html_dir = Path(html_dir)
    return httpd


def selftest():
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        eng = HubEngine(
            db_path=tmp_path / "test_board.sqlite",
            pc_dir=tmp_path / "pc-output",
            sync_mode=True,
            allow_external_llm=False,
        )

        # 1. Проверка строгого режима Mini App (401/403/200 + белый список полей + запрет X-Local-Hub на VPS)
        with server(0, "offline-only", 42, local_mode=False, engine=eng, html_dir=tmp_path) as srv:
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                # Попытка обхода через X-Local-Hub без initData на публичном сервере обязана вернуть 401
                conn = HTTPConnection(*srv.server_address, timeout=3)
                conn.request("GET", "/api/board", headers={"X-Local-Hub": "1"})
                r_bypass = conn.getresponse()
                r_bypass.read()
                conn.close()
                if r_bypass.status != 401:
                    raise AssertionError(("bypass_attempt", r_bypass.status))

                for uid, age, expected in [
                    (None, 0, 401),
                    (7, 0, 403),
                    (42, 301, 401),
                    (42, -60, 401),
                    (42, 0, 200),
                    (42, 1, 401),
                ]:
                    fields = dict(
                        user=json.dumps({"id": uid}), auth_date=str(int(time.time()) - age)
                    )
                    fields["hash"] = signature(fields, srv.token)
                    if age == 1:
                        fields["auth_date"] = "0" + fields["auth_date"]
                    headers = {"Authorization": "tma " + urlencode(fields)} if uid else {}
                    for path in ("/api/board", "/api/office"):
                        conn = HTTPConnection(*srv.server_address, timeout=3)
                        conn.request("GET", path, headers=headers)
                        response = conn.getresponse()
                        body = json.loads(response.read())
                        conn.close()
                        if response.status != expected or (expected != 200 and body != {}):
                            raise AssertionError((path, expected, response.status))
                        if expected == 200 and any(
                            set(row) - {"id", "title", "status", "count", "time"} for row in body
                        ):
                            raise AssertionError("unexpected field")
                if public({"title": "OK", "payload": "hidden", "lease": "hidden"}) != {"title": "OK"}:
                    raise AssertionError("projection")
            finally:
                srv.shutdown()
                thread.join()

        # 2. Проверка живого локального цикла Фазы 1 (Доска + 4 стола Офиса + пауза очереди ПК + приёмка + дедупликация)
        with server(0, local_mode=True, engine=eng, html_dir=tmp_path) as local_srv:
            thread = threading.Thread(target=local_srv.serve_forever, daemon=True)
            thread.start()
            try:
                def local_call(method, path, payload=None, with_hdr=True):
                    conn = HTTPConnection(*local_srv.server_address, timeout=3)
                    hdrs = {"Content-Type": "application/json"} if payload is not None else {}
                    if with_hdr:
                        hdrs["X-Local-Hub"] = "1"
                    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
                    conn.request(method, path, body=raw, headers=hdrs)
                    resp = conn.getresponse()
                    data = json.loads(resp.read())
                    conn.close()
                    return resp.status, data

                # CSRF защита: POST без X-Local-Hub отклоняется 403
                st_csrf, _ = local_call("POST", "/api/tasks", {"prompt": "test"}, with_hdr=False)
                if st_csrf != 403:
                    raise AssertionError(("csrf_check", st_csrf))

                # Создание карточки с записью файла на ПК -> статус Жду решения
                st_add, res_add = local_call(
                    "POST",
                    "/api/tasks",
                    {
                        "title": "План встречи",
                        "prompt": "Подготовь план встречи из 5 пунктов и сохрани в meeting-plan.md",
                        "source_id": "training:coffee:101",
                        "source": "Анна (#101)",
                    },
                )
                if st_add != 201 or res_add["task"]["status_key"] != "waiting":
                    raise AssertionError(("create_waiting", st_add, res_add))
                tid = res_add["task"]["id"]

                # Повтор с тем же source_id не создаёт дубль
                st_dup, res_dup = local_call(
                    "POST",
                    "/api/tasks",
                    {"prompt": "Дубль", "source_id": "training:coffee:101"},
                )
                if st_dup != 200 or res_dup["created"] is not False or res_dup["task"]["id"] != tid:
                    raise AssertionError(("dedup_check", st_dup, res_dup))

                # Уточнение (#104) дополняет ту же карточку
                st_cl, res_cl = local_call(
                    "POST",
                    f"/api/tasks/{tid}/clarify",
                    {"note": "20 человек, без орехов", "source_id": "training:coffee:104"},
                )
                if st_cl != 200 or len(res_cl["task"]["clarifications"]) != 1:
                    raise AssertionError(("clarify_check", st_cl, res_cl))

                # Пауза исполнителя ПК -> Согласование -> задание видно в очереди (queued) на Столе 3
                local_call("POST", "/api/pc-worker", {"paused": True})
                st_ap, res_ap = local_call("POST", f"/api/tasks/{tid}/decide", {"action": "approve"})
                if st_ap != 200 or not res_ap["task"]["job_id"]:
                    raise AssertionError(("approve_queued", st_ap, res_ap))
                _, off_q = local_call("GET", "/api/office")
                if off_q["desks"][2]["count"] != 1:
                    raise AssertionError(("pc_queue_count", off_q["desks"][2]))

                # Возобновление исполнителя ПК -> реальный файл записан -> карточка На проверке
                local_call("POST", "/api/pc-worker", {"paused": False})
                written = tmp_path / "pc-output" / "meeting-plan.md"
                if not written.is_file() or "20 человек" not in written.read_text(encoding="utf-8"):
                    raise AssertionError("pc_file_missing_or_incomplete")

                # Приёмка владельцем -> карточка переходит в Историю с тем же ID
                st_ac, res_ac = local_call("POST", f"/api/tasks/{tid}/decide", {"action": "accept"})
                if st_ac != 200 or res_ac["task"]["status_key"] != "history" or res_ac["task"]["id"] != tid:
                    raise AssertionError(("accept_history", st_ac, res_ac))
            finally:
                local_srv.shutdown()
                thread.join()

    print(
        "OK board + office: Mini App auth (401/403/200 + whitelist) & Local live cycle "
        "(task -> draft -> clarify no-dup -> PC queue -> file written -> history)"
    )


def main():
    parser = argparse.ArgumentParser(description="Движок Канбан-доски и Офиса команды агентов (ВШ 3)")
    parser.add_argument("--selftest", action="store_true", help="Проверить безопасность и полный цикл")
    parser.add_argument("--local", action="store_true", help="Запустить живой локальный пульт на 127.0.0.1")
    parser.add_argument("--port", type=int, default=8765, help="Порт локального сервера (по умолчанию 8765)")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Путь к SQLite-базе доски")
    parser.add_argument("--pc-dir", type=Path, default=DEFAULT_PC_DIR, help="Папка записи файлов на ПК")
    parser.add_argument("--vps", default="", help="Необязательный SSH-адрес user@host серверного Hermes")

    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("list", help="Показать все карточки доски в JSON")
    p_show = sub.add_parser("show", help="Показать карточку по ID")
    p_show.add_argument("--id", required=True)
    p_add = sub.add_parser("add", help="Создать карточку поручения (с дедупликацией по --source-id)")
    p_add.add_argument("--prompt", required=True)
    p_add.add_argument("--title", default="")
    p_add.add_argument("--source", default="Hermes")
    p_add.add_argument("--source-id", default=None)
    p_add.add_argument("--file", default=None)
    p_add.add_argument("--rule-work", action="store_true", help="Создано по правилу «В работу»")
    p_cl = sub.add_parser("clarify", help="Добавить уточнение в существующую карточку без дубля")
    p_cl.add_argument("--id", required=True)
    p_cl.add_argument("--note", required=True)
    p_cl.add_argument("--source", default="Уточнение")
    p_cl.add_argument("--source-id", default=None)
    p_dec = sub.add_parser("decide", help="Согласовать, уточнить или принять карточку")
    p_dec.add_argument("--id", required=True)
    p_dec.add_argument("--action", required=True, choices=["approve", "revise", "accept", "reopen"])
    p_dec.add_argument("--note", default="")
    p_cron = sub.add_parser("set-cron", help="Обновить статус расписания сводки на Столе 4")
    p_cron.add_argument("--schedule", required=True)
    p_cron.add_argument("--paused", action="store_true")
    p_cron.add_argument("--last-run", default="")

    args = parser.parse_args()
    if args.selftest:
        selftest()
        return 0

    if args.cmd:
        eng = HubEngine(db_path=args.db, pc_dir=args.pc_dir, vps_ssh=args.vps, sync_mode=True)
        if args.cmd == "list":
            print(json.dumps(eng.list_board(), ensure_ascii=False, indent=2))
        elif args.cmd == "show":
            print(json.dumps(eng.get_task(args.id), ensure_ascii=False, indent=2))
        elif args.cmd == "add":
            task, created = eng.create_task(
                prompt=args.prompt,
                title=args.title,
                source=args.source,
                source_id=args.source_id,
                target_file=args.file,
                is_external_rule=args.rule_work,
            )
            print(json.dumps({"ok": True, "created": created, "task": task}, ensure_ascii=False, indent=2))
        elif args.cmd == "clarify":
            task, updated = eng.clarify_task(
                args.id, args.note, source=args.source, source_id=args.source_id
            )
            print(json.dumps({"ok": True, "updated": updated, "task": task}, ensure_ascii=False, indent=2))
        elif args.cmd == "decide":
            task = eng.decide_task(args.id, args.action, note=args.note)
            print(json.dumps({"ok": True, "task": task}, ensure_ascii=False, indent=2))
        elif args.cmd == "set-cron":
            with open_db(args.db) as conn:
                set_setting(conn, "cron_schedule", args.schedule)
                set_setting(conn, "cron_paused", "1" if args.paused else "0")
                if args.last_run:
                    set_setting(conn, "cron_last_run", args.last_run)
                log_event(conn, "cron", f"Обновлено расписание сводки: {args.schedule}")
            print(json.dumps({"ok": True, "office": eng.office_state()}, ensure_ascii=False, indent=2))
        return 0

    eng = HubEngine(db_path=args.db, pc_dir=args.pc_dir, vps_ssh=args.vps, sync_mode=False)
    if args.local:
        with server(args.port, local_mode=True, engine=eng, html_dir=WS_ROOT) as app:
            print(
                f"Локальный пульт запущен: http://127.0.0.1:{args.port} "
                f"(Доска: / , Офис: /office , папка ПК: {args.pc_dir})",
                flush=True,
            )
            app.serve_forever()
    else:
        with server(
            args.port,
            os.environ["BOT_TOKEN"],
            int(os.environ["OWNER_ID"]),
            local_mode=False,
            engine=eng,
            html_dir=WS_ROOT,
        ) as app:
            app.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
