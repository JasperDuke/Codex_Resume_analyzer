from __future__ import annotations

import json
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import urllib.request
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse


ROOT = Path(__file__).resolve().parent
STATIC_DIR = ROOT / "static"
DATA_DIR = ROOT / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "resume_analyzer.sqlite3"
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
ALLOWED_EXTENSIONS = {".pdf", ".docx"}
EVENT_RE = re.compile(r"^event_[a-f0-9]{24}$")

DATA_DIR.mkdir(exist_ok=True)
UPLOAD_DIR.mkdir(exist_ok=True)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connection() -> sqlite3.Connection:
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def init_db() -> None:
    with connection() as db:
        db.execute(
            """CREATE TABLE IF NOT EXISTS analyses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT UNIQUE NOT NULL,
                resume_filename TEXT NOT NULL,
                resume_file TEXT NOT NULL,
                job_description TEXT NOT NULL,
                atenxion_url TEXT NOT NULL,
                status TEXT NOT NULL,
                result TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        db.execute(
            """CREATE TABLE IF NOT EXISTS resumes (
                id TEXT PRIMARY KEY,
                filename TEXT NOT NULL,
                stored_filename TEXT NOT NULL,
                size INTEGER NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )


def json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def valid_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def normalized_url(value: str) -> str:
    return value.strip().rstrip("/")


def file_url(filename: str) -> str:
    base = os.environ.get("PUBLIC_FILE_BASE", "").strip().rstrip("/")
    return f"{base}/files/{filename}" if base else f"/files/{filename}"


def send_trigger(event_id: str, job_description: str, attachment: str, base_url: str, token: str) -> None:
    endpoint = f"{base_url}/api/trigger/agent-trigger"
    payload = json_bytes({"event_id": event_id, "jobDescription": job_description, "attachments": [attachment]})
    request = urllib.request.Request(
        endpoint,
        data=payload,
        method="POST",
        headers={"Authorization": token, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.status < 200 or response.status >= 300:
                raise RuntimeError(f"Atenxion returned HTTP {response.status}")
    except Exception:
        with connection() as db:
            db.execute(
                "UPDATE analyses SET status = ?, updated_at = ? WHERE event_id = ? AND status != 'completed'",
                ("failed", utc_now(), event_id),
            )


OPENAPI = {
    "openapi": "3.0.3",
    "info": {"title": "Resume Analyzer Callback API", "version": "1.0.0", "description": "Receives completed resume analysis results from Atenxion."},
    "servers": [{"url": os.environ.get("PUBLIC_FILE_BASE", "http://localhost:8000")}],
    "paths": {
        "/api/analysis/result": {
            "post": {
                "summary": "Receive a completed resume analysis",
                "operationId": "receiveAnalysisResult",
                "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/AnalysisResult"}, "example": {"event_id": "event_32619ea0db73", "overallScore": 87, "skillsDetected": ["Python", "FastAPI"], "experience": {"summary": "4 years of backend development experience", "years": 4}, "education": ["Bachelor of Computer Science"], "missingInformation": ["AWS experience is not clearly mentioned"], "strengths": ["Strong Python backend experience"], "improvementSuggestions": ["Add measurable results to project descriptions"]}}}},
                "responses": {
                    "200": {"description": "Result saved", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/CallbackSuccess"}}}},
                    "400": {"description": "Invalid payload"},
                    "404": {"description": "Unknown event ID"},
                },
            }
        }
    },
    "components": {
        "schemas": {
            "AnalysisResult": {"type": "object", "required": ["event_id"], "properties": {"event_id": {"type": "string", "example": "event_32619ea0db73"}, "overallScore": {"type": "number", "minimum": 0, "maximum": 100}, "skillsDetected": {"type": "array", "items": {"type": "string"}}, "experience": {"type": "object", "properties": {"summary": {"type": "string"}, "years": {"type": "number"}}}, "education": {"type": "array", "items": {"type": "string"}}, "missingInformation": {"type": "array", "items": {"type": "string"}}, "strengths": {"type": "array", "items": {"type": "string"}}, "improvementSuggestions": {"type": "array", "items": {"type": "string"}}}},
            "CallbackSuccess": {"type": "object", "properties": {"success": {"type": "boolean"}, "event_id": {"type": "string"}, "status": {"type": "string", "example": "completed"}}},
        }
    },
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        print(f"{self.address_string()} - {fmt % args}")

    def respond(self, status: int, body: object, content_type: str = "application/json") -> None:
        raw = body if isinstance(body, bytes) else json_bytes(body)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def error(self, status: int, message: str) -> None:
        self.respond(status, {"success": False, "error": message})

    def read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 2 * 1024 * 1024:
            raise ValueError("Request body is too large")
        value = json.loads(self.rfile.read(length).decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("JSON object required")
        return value

    def do_GET(self) -> None:
        path = unquote(urlparse(self.path).path)
        if path == "/health":
            self.respond(200, {"status": "ok"})
        elif path == "/api/openapi.json":
            self.respond(200, OPENAPI)
        elif path.startswith("/api/analysis/"):
            self.get_analysis(path.rsplit("/", 1)[-1])
        elif path.startswith("/files/"):
            self.get_file(path.rsplit("/", 1)[-1])
        elif path == "/" or path == "/index.html":
            self.serve_static("index.html", "text/html; charset=utf-8")
        elif path in {"/styles.css", "/app.js"}:
            self.serve_static(path[1:], mimetypes.guess_type(path)[0] or "text/plain")
        else:
            self.error(404, "Not found")

    def serve_static(self, filename: str, content_type: str) -> None:
        target = (STATIC_DIR / filename).resolve()
        if STATIC_DIR.resolve() not in target.parents or not target.is_file():
            self.error(404, "Not found")
            return
        self.respond(200, target.read_bytes(), content_type)

    def get_file(self, filename: str) -> None:
        if not filename or Path(filename).name != filename:
            self.error(404, "File not found")
            return
        target = UPLOAD_DIR / filename
        if not target.is_file():
            self.error(404, "File not found")
            return
        self.respond(200, target.read_bytes(), mimetypes.guess_type(filename)[0] or "application/octet-stream")

    def get_analysis(self, event_id: str) -> None:
        with connection() as db:
            row = db.execute("SELECT event_id, status, result FROM analyses WHERE event_id = ?", (event_id,)).fetchone()
        if not row:
            self.error(404, "Unknown event_id")
            return
        body = {"event_id": row["event_id"], "status": row["status"]}
        if row["result"]:
            body["result"] = json.loads(row["result"])
        self.respond(200, {"success": True, "data": body})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/resumes":
                self.upload_resume()
            elif path == "/api/analyze":
                self.analyze()
            elif path == "/api/analysis/result":
                self.callback()
            else:
                self.error(404, "Not found")
        except ValueError as exc:
            self.error(400, str(exc))
        except Exception:
            self.error(500, "Internal server error")

    def upload_resume(self) -> None:
        if not self.headers.get("Content-Type", "").startswith("multipart/form-data"):
            raise ValueError("Multipart upload required")
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {self.headers.get('Content-Type')}\r\nMIME-Version: 1.0\r\n\r\n".encode() + raw
        )
        item = next((part for part in message.iter_attachments() if part.get_param("name", header="content-disposition") == "file"), None)
        if not item or not item.get_filename():
            raise ValueError("Resume file is required")
        original = Path(item.get_filename()).name
        ext = Path(original).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise ValueError("Only PDF and DOCX files are supported")
        data = item.get_payload(decode=True) or b""
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError("Resume must be 10 MB or smaller")
        resume_id = f"resume_{secrets.token_hex(10)}"
        stored = f"{resume_id}{ext}"
        (UPLOAD_DIR / stored).write_bytes(data)
        now = utc_now()
        with connection() as db:
            db.execute("INSERT INTO resumes VALUES (?, ?, ?, ?, ?)", (resume_id, original, stored, len(data), now))
        self.respond(201, {"success": True, "data": {"id": resume_id, "filename": original, "storedFilename": stored, "size": len(data), "url": file_url(stored)}})

    def analyze(self) -> None:
        body = self.read_json()
        resume_id = str(body.get("resumeId", "")).strip()
        job = str(body.get("jobDescription", "")).strip()
        base = normalized_url(str(body.get("atenxionUrl", "")))
        token = str(body.get("atenxionToken", "")).strip()
        if not resume_id:
            raise ValueError("Please upload a resume.")
        if not job:
            raise ValueError("Please enter a job description.")
        if not valid_url(base):
            raise ValueError("Please provide a valid Atenxion URL.")
        if not token:
            raise ValueError("Please configure the Atenxion URL and token first.")
        with connection() as db:
            resume = db.execute("SELECT * FROM resumes WHERE id = ?", (resume_id,)).fetchone()
        if not resume:
            raise ValueError("Please upload a resume.")
        event_id = f"event_{secrets.token_hex(12)}"
        now = utc_now()
        with connection() as db:
            db.execute("INSERT INTO analyses (event_id, resume_filename, resume_file, job_description, atenxion_url, status, result, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (event_id, resume["filename"], resume["stored_filename"], job, base, "analyzing", None, now, now))
        thread = threading.Thread(target=send_trigger, args=(event_id, job, file_url(resume["stored_filename"]), base, token), daemon=True)
        thread.start()
        self.respond(202, {"success": True, "data": {"event_id": event_id, "status": "analyzing"}})

    def callback(self) -> None:
        body = self.read_json()
        event_id = str(body.get("event_id", "")).strip()
        if not EVENT_RE.fullmatch(event_id):
            raise ValueError("Invalid event_id")
        result = {key: body[key] for key in ("overallScore", "skillsDetected", "experience", "education", "missingInformation", "strengths", "improvementSuggestions") if key in body}
        if "overallScore" in result and (not isinstance(result["overallScore"], (int, float)) or not 0 <= result["overallScore"] <= 100):
            raise ValueError("overallScore must be between 0 and 100")
        with connection() as db:
            existing = db.execute("SELECT event_id FROM analyses WHERE event_id = ?", (event_id,)).fetchone()
            if not existing:
                self.error(404, "Unknown event_id")
                return
            db.execute("UPDATE analyses SET result = ?, status = ?, updated_at = ? WHERE event_id = ?", (json.dumps(result), "completed", utc_now(), event_id))
        self.respond(200, {"success": True, "event_id": event_id, "status": "completed"})

    def do_DELETE(self) -> None:
        path = unquote(urlparse(self.path).path)
        if not path.startswith("/api/resumes/"):
            self.error(404, "Not found")
            return
        resume_id = path.rsplit("/", 1)[-1]
        with connection() as db:
            row = db.execute("SELECT stored_filename FROM resumes WHERE id = ?", (resume_id,)).fetchone()
            if not row:
                self.error(404, "Resume not found")
                return
            db.execute("DELETE FROM resumes WHERE id = ?", (resume_id,))
        try:
            (UPLOAD_DIR / row["stored_filename"]).unlink()
        except FileNotFoundError:
            pass
        self.respond(200, {"success": True})


if __name__ == "__main__":
    init_db()
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"Resume Analyzer running at http://localhost:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()
