#!/usr/bin/env python3
"""
================================================================================
NOVA AI - COMPLETE SINGLE-FILE PLATFORM
================================================================================
Merges all modules from ai_platform_bundle.zip (including ai_platform_core.py,
built-in utility plugins, SQLite-backed task persistence, HTML dashboard,
billing/quotas, OAuth2 connectors, all 13 AI/creative/build/sandbox plugins,
Streamlit UI, LoRA fine-tuning worker, and embedded config files).

USAGE:
  1. Run Backend API:
       uvicorn nova_ai:app --reload
     (or: python nova_ai.py api)

  2. Run Streamlit Frontend UI:
       streamlit run nova_ai.py -- ui
     (or: python nova_ai.py ui)

  3. Run LoRA Fine-Tuning:
       python nova_ai.py finetune --model Qwen/Qwen2.5-0.5B --data train.jsonl

  4. Extract config files (.env.example, requirements.txt, Dockerfile, docker-compose.yml, README.md):
       python nova_ai.py extract-configs
================================================================================
"""

import argparse
import ast
import base64
import glob
import hashlib
import io
import json
import operator
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

APP_VERSION = "2.0.0"
UPDATE_FEED = os.getenv("NOVA_UPDATE_FEED", "")

# ------------------------------------------------------------------------------
# CONFIGURATION & CONSTANTS
# ------------------------------------------------------------------------------
DB_PATH = os.getenv("NOVA_DB_PATH", "platform.db")
PLATFORM_API_KEY = os.getenv("PLATFORM_API_KEY", "")
db_lock = threading.Lock()

# ------------------------------------------------------------------------------
# 1. DATABASE, TASK PERSISTENCE, BILLING & QUOTAS
# ------------------------------------------------------------------------------
def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id TEXT PRIMARY KEY,
                plugin TEXT NOT NULL,
                payload TEXT NOT NULL,
                status TEXT NOT NULL,
                result TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()


def save_task(task_id, plugin, payload, status, result=None, error=None):
    now = datetime.now(timezone.utc).isoformat()
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO tasks (id, plugin, payload, status, result, error, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                task_id,
                plugin,
                json.dumps(payload),
                status,
                json.dumps(result) if result is not None else None,
                error,
                now,
                now,
            ),
        )
        conn.commit()


def update_task(task_id, status, result=None, error=None):
    now = datetime.now(timezone.utc).isoformat()
    with db_lock, sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "UPDATE tasks SET status=?, result=?, error=?, updated_at=? WHERE id=?",
            (status, json.dumps(result) if result is not None else None, error, now, task_id),
        )
        conn.commit()


def get_task(task_id):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        return None
    data = dict(row)
    data["payload"] = json.loads(data["payload"])
    data["result"] = json.loads(data["result"]) if data["result"] else None
    return data


def list_tasks(limit=50):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
    return [dict(r) for r in rows]


def init_quota_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage (
                subject TEXT NOT NULL,
                day TEXT NOT NULL,
                requests INTEGER NOT NULL DEFAULT 0,
                credits REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (subject, day)
            )
            """
        )
        conn.commit()


def subject_from_key(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()[:16]


def get_usage(subject: str, day: Optional[str] = None):
    day = day or datetime.now(timezone.utc).date().isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT requests, credits FROM usage WHERE subject=? AND day=?",
            (subject, day),
        ).fetchone()
    return {"requests": row["requests"] if row else 0, "credits": row["credits"] if row else 0}


def check_quota(subject: str, cost: float = 1.0, daily_limit: float = 1000.0):
    usage = get_usage(subject)
    if usage["credits"] + cost > daily_limit:
        raise RuntimeError(
            "Daily quota exceeded: " + str(usage["credits"]) + "/" + str(daily_limit)
        )
    return True


def record_usage(subject: str, cost: float = 1.0):
    day = datetime.now(timezone.utc).date().isoformat()
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO usage (subject, day, requests, credits)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(subject, day) DO UPDATE SET
                requests = usage.requests + 1,
                credits = usage.credits + excluded.credits
            """,
            (subject, day, cost),
        )
        conn.commit()
    return get_usage(subject, day)


# ------------------------------------------------------------------------------
# 2. OAUTH CONNECTORS & CONNECTOR MANIFESTS
# ------------------------------------------------------------------------------
PROVIDERS = {
    "google": {
        "auth_url": "https://accounts.google.com/o/oauth2/v2/auth",
        "token_url": "https://oauth2.googleapis.com/token",
        "scopes": [
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.send",
            "https://www.googleapis.com/auth/drive.readonly",
            "https://www.googleapis.com/auth/calendar.readonly",
        ],
        "client_id": "GOOGLE_CLIENT_ID",
        "client_secret": "GOOGLE_CLIENT_SECRET",
    },
    "notion": {
        "auth_url": "https://api.notion.com/v1/oauth/authorize",
        "token_url": "https://api.notion.com/v1/oauth/token",
        "scopes": [],
        "client_id": "NOTION_CLIENT_ID",
        "client_secret": "NOTION_CLIENT_SECRET",
    },
    "slack": {
        "auth_url": "https://slack.com/oauth/v2/authorize",
        "token_url": "https://slack.com/api/oauth.v2.access",
        "scopes": ["channels:read", "chat:write", "users:read"],
        "client_id": "SLACK_CLIENT_ID",
        "client_secret": "SLACK_CLIENT_SECRET",
    },
}

CONNECTORS = [
    {"name": "gmail", "auth": "oauth2", "scopes": ["gmail.readonly", "gmail.send"], "status": "available"},
    {"name": "google_drive", "auth": "oauth2", "scopes": ["drive.readonly"], "status": "available"},
    {"name": "google_calendar", "auth": "oauth2", "scopes": ["calendar.readonly"], "status": "available"},
    {"name": "notion", "auth": "oauth2", "scopes": ["read", "write"], "status": "available"},
    {"name": "slack", "auth": "oauth2", "scopes": ["channels:read", "chat:write"], "status": "available"},
    {"name": "github", "auth": "oauth2", "scopes": ["repo"], "status": "available"},
    {"name": "web_search", "auth": "api_key", "scopes": ["search"], "status": "available"},
    {"name": "postgres", "auth": "connection_string", "scopes": ["read", "write"], "status": "available"},
]


def init_oauth_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS oauth_tokens (
                provider TEXT PRIMARY KEY,
                access_token TEXT NOT NULL,
                refresh_token TEXT,
                token_type TEXT,
                scope TEXT,
                expires_at REAL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS oauth_states (
                state TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                created_at REAL NOT NULL
            )
            """
        )
        conn.commit()


def save_token(provider, data):
    expires_at = None
    if data.get("expires_in"):
        expires_at = time.time() + int(data["expires_in"])
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            """
            INSERT INTO oauth_tokens
            (provider, access_token, refresh_token, token_type, scope, expires_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider) DO UPDATE SET
                access_token=excluded.access_token,
                refresh_token=COALESCE(excluded.refresh_token, oauth_tokens.refresh_token),
                token_type=excluded.token_type,
                scope=excluded.scope,
                expires_at=excluded.expires_at,
                updated_at=excluded.updated_at
            """,
            (
                provider,
                data.get("access_token", ""),
                data.get("refresh_token"),
                data.get("token_type"),
                data.get("scope"),
                expires_at,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        conn.commit()


def load_token(provider):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM oauth_tokens WHERE provider=?", (provider,)).fetchone()
    return dict(row) if row else None


def refresh_token(provider):
    import requests
    token = load_token(provider)
    if not token or not token.get("refresh_token"):
        return None
    cfg = PROVIDERS[provider]
    if provider == "notion":
        return None
    payload = {
        "client_id": os.getenv(cfg["client_id"]),
        "client_secret": os.getenv(cfg["client_secret"]),
        "grant_type": "refresh_token",
        "refresh_token": token["refresh_token"],
    }
    response = requests.post(cfg["token_url"], data=payload, timeout=30)
    response.raise_for_status()
    data = response.json()
    save_token(provider, data)
    return data.get("access_token")


def get_access_token(provider):
    token = load_token(provider)
    if not token:
        raise RuntimeError(provider + " is not connected")
    if token.get("expires_at") and token["expires_at"] < time.time() + 60:
        refreshed = refresh_token(provider)
        if refreshed:
            return refreshed
    return token["access_token"]


# ------------------------------------------------------------------------------
# 3. PLUGIN SYSTEM & BUILT-IN UTILITIES (from ai_platform_core.py)
# ------------------------------------------------------------------------------
class Plugin:
    name = "base"
    description = ""
    permissions: List[str] = []
    input_schema: Dict[str, Any] = {}

    def run(self, payload: Dict[str, Any]) -> Any:
        raise NotImplementedError


class CalculatorPlugin(Plugin):
    name = "calculator"
    description = "Evaluate a safe arithmetic expression."
    permissions = []
    input_schema = {"expression": "string"}

    def run(self, payload):
        expression = str(payload.get("expression", ""))
        allowed = {
            ast.Add: operator.add, ast.Sub: operator.sub,
            ast.Mult: operator.mul, ast.Div: operator.truediv,
            ast.Pow: operator.pow, ast.Mod: operator.mod,
            ast.USub: operator.neg, ast.UAdd: operator.pos,
        }

        def evaluate(node):
            if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
                return node.value
            if isinstance(node, ast.Num):
                return node.n
            if isinstance(node, ast.BinOp) and type(node.op) in allowed:
                return allowed[type(node.op)](evaluate(node.left), evaluate(node.right))
            if isinstance(node, ast.UnaryOp) and type(node.op) in allowed:
                return allowed[type(node.op)](evaluate(node.operand))
            raise ValueError("Unsupported expression")

        return {"result": evaluate(ast.parse(expression, mode="eval").body)}


class WordCountPlugin(Plugin):
    name = "word_count"
    description = "Count words, characters, and lines in text."
    permissions = []
    input_schema = {"text": "string"}

    def run(self, payload):
        text = str(payload.get("text", ""))
        return {
            "words": len(text.split()),
            "characters": len(text),
            "lines": len(text.splitlines()),
        }


class JsonFormatPlugin(Plugin):
    name = "json_format"
    description = "Validate and pretty-print JSON."
    permissions = []
    input_schema = {"json_text": "string"}

    def run(self, payload):
        parsed = json.loads(payload.get("json_text", ""))
        return {"formatted": json.dumps(parsed, indent=2)}


class HashPlugin(Plugin):
    name = "hash_text"
    description = "Generate SHA-256 hash of text."
    permissions = []
    input_schema = {"text": "string"}

    def run(self, payload):
        text = str(payload.get("text", "")).encode("utf-8")
        return {"sha256": hashlib.sha256(text).hexdigest()}


class TimestampPlugin(Plugin):
    name = "timestamp"
    description = "Return the current UTC time."
    permissions = []
    input_schema = {}

    def run(self, payload):
        return {"utc": datetime.now(timezone.utc).isoformat()}


class Registry:
    def __init__(self):
        self.plugins: Dict[str, Plugin] = {}

    def register(self, plugin: Plugin):
        self.plugins[plugin.name] = plugin

    def get(self, name: str) -> Plugin:
        if name not in self.plugins:
            raise KeyError(f"Unknown plugin: {name}")
        return self.plugins[name]

    def list(self):
        return [
            {
                "name": p.name,
                "description": p.description,
                "permissions": p.permissions,
                "input_schema": p.input_schema,
            }
            for p in self.plugins.values()
        ]


# ------------------------------------------------------------------------------
# 4. AI, SANDBOX, APK & GODOT PLUGINS (from ai_plugins.py)
# ------------------------------------------------------------------------------
def _openai():
    from openai import OpenAI
    key = os.getenv("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("OPENAI_API_KEY is not set.")
    return OpenAI(api_key=key)


class AIChatPlugin(Plugin):
    name = "ai_chat"
    description = "Chat with an OpenAI model."
    permissions = ["network:outbound"]
    input_schema = {"prompt": "string", "system": "string (optional)"}

    def run(self, payload):
        prompt = str(payload.get("prompt", "")).strip()
        if not prompt:
            raise ValueError("prompt is required")
        system = payload.get("system") or "You are a helpful assistant."
        response = _openai().chat.completions.create(
            model=os.getenv("CHAT_MODEL", "gpt-4o-mini"),
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
        )
        return {"answer": response.choices[0].message.content}


class TranslatePlugin(Plugin):
    name = "translate"
    description = "Translate text into any target language."
    permissions = ["network:outbound"]
    input_schema = {"text": "string", "target_language": "string"}

    def run(self, payload):
        text = str(payload.get("text", "")).strip()
        target = str(payload.get("target_language", "English")).strip()
        if not text:
            raise ValueError("text is required")
        response = _openai().chat.completions.create(
            model=os.getenv("CHAT_MODEL", "gpt-4o-mini"),
            messages=[
                {
                    "role": "system",
                    "content": f"Translate into {target}. Preserve meaning and tone. Return only the translation.",
                },
                {"role": "user", "content": text},
            ],
            temperature=0.2,
        )
        return {"translation": response.choices[0].message.content}


class WebSearchPlugin(Plugin):
    name = "web_search"
    description = "Search the web and return titles, links, and snippets."
    permissions = ["network:outbound"]
    input_schema = {"query": "string", "max_results": "integer (optional)"}

    def run(self, payload):
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
        query = str(payload.get("query", "")).strip()
        if not query:
            raise ValueError("query is required")
        limit = int(payload.get("max_results", 5))
        with DDGS() as ddgs:
            results = list(ddgs.text(query, max_results=limit))
        return {
            "results": [
                {"title": r.get("title"), "url": r.get("href"), "snippet": r.get("body")}
                for r in results
            ]
        }


class ImageGeneratePlugin(Plugin):
    name = "image_generate"
    description = "Generate an image from a prompt."
    permissions = ["network:outbound", "files:write"]
    input_schema = {"prompt": "string", "size": "string (optional)"}

    def run(self, payload):
        prompt = str(payload.get("prompt", "")).strip()
        if not prompt:
            raise ValueError("prompt is required")
        response = _openai().images.generate(
            model=os.getenv("IMAGE_MODEL", "gpt-image-1"),
            prompt=prompt,
            size=payload.get("size", "1024x1024"),
        )
        item = response.data[0]
        if getattr(item, "b64_json", None):
            return {"image_base64": item.b64_json, "format": "png"}
        return {"image_url": getattr(item, "url", None)}


class TranscribePlugin(Plugin):
    name = "transcribe"
    description = "Transcribe base64-encoded audio."
    permissions = ["network:outbound"]
    input_schema = {"audio_base64": "string", "filename": "string (optional)"}

    def run(self, payload):
        audio = base64.b64decode(payload.get("audio_base64", ""))
        buffer = BytesIO(audio)
        buffer.name = payload.get("filename", "audio.wav")
        response = _openai().audio.transcriptions.create(
            model=os.getenv("STT_MODEL", "whisper-1"),
            file=buffer,
        )
        return {"transcript": response.text}


class TTSPlugin(Plugin):
    name = "text_to_speech"
    description = "Convert text into speech and return base64 audio."
    permissions = ["network:outbound", "files:write"]
    input_schema = {"text": "string", "voice": "string (optional)"}

    def run(self, payload):
        text = str(payload.get("text", "")).strip()
        if not text:
            raise ValueError("text is required")
        response = _openai().audio.speech.create(
            model=os.getenv("TTS_MODEL", "gpt-4o-mini-tts"),
            voice=payload.get("voice", "alloy"),
            input=text,
        )
        return {
            "audio_base64": base64.b64encode(response.content).decode("utf-8"),
            "format": "mp3",
        }


class PDFReadPlugin(Plugin):
    name = "pdf_read"
    description = "Extract text from a base64-encoded PDF."
    permissions = ["files:read"]
    input_schema = {"pdf_base64": "string", "max_pages": "integer (optional)"}

    def run(self, payload):
        from pypdf import PdfReader
        data = base64.b64decode(payload.get("pdf_base64", ""))
        reader = PdfReader(BytesIO(data))
        max_pages = int(payload.get("max_pages", len(reader.pages)))
        pages = [page.extract_text() or "" for page in reader.pages[:max_pages]]
        return {"page_count": len(reader.pages), "text": "\n\n".join(pages)}


class BuildAPKPlugin(Plugin):
    name = "build_apk"
    description = "Build a debug APK from a base64-encoded Android Gradle project ZIP."
    permissions = ["files:read", "files:write", "code:execute", "network:outbound"]
    input_schema = {"zip_base64": "string", "timeout_seconds": "integer (optional, max 900)"}

    MAX_ZIP_BYTES = 200 * 1024 * 1024
    MAX_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024

    def _safe_extract(self, archive, destination):
        total = 0
        root = os.path.realpath(destination)
        for member in archive.infolist():
            target = os.path.realpath(os.path.join(destination, member.filename))
            if os.path.commonpath([root, target]) != root:
                raise ValueError("Unsafe path in ZIP: " + member.filename)
            if member.is_dir():
                continue
            total += member.file_size
            if total > self.MAX_UNCOMPRESSED_BYTES:
                raise ValueError("ZIP expands beyond the 1 GB limit")
            if (member.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("Symlinks are not allowed")
        archive.extractall(destination)

    def run(self, payload):
        raw = base64.b64decode(payload.get("zip_base64", ""))
        if not raw:
            raise ValueError("zip_base64 is required")
        if len(raw) > self.MAX_ZIP_BYTES:
            raise ValueError("ZIP exceeds the 200 MB limit")

        timeout = min(int(payload.get("timeout_seconds", 600)), 900)
        workdir = tempfile.mkdtemp(prefix="apk_build_")
        try:
            archive_path = os.path.join(workdir, "project.zip")
            with open(archive_path, "wb") as f:
                f.write(raw)

            extract_dir = os.path.join(workdir, "src")
            os.makedirs(extract_dir)
            with zipfile.ZipFile(archive_path) as archive:
                self._safe_extract(archive, extract_dir)

            roots = [
                os.path.dirname(gradlew)
                for gradlew in glob.glob(os.path.join(extract_dir, "**", "gradlew"), recursive=True)
            ]
            if not roots:
                raise ValueError(
                    "No Android Gradle project found. The ZIP must contain gradlew, "
                    "settings.gradle, and an app module."
                )

            project_dir = roots[0]
            gradlew_path = os.path.join(project_dir, "gradlew")
            os.chmod(gradlew_path, 0o755)

            env = os.environ.copy()
            env.setdefault("JAVA_HOME", os.getenv("JAVA_HOME", ""))
            env.setdefault("ANDROID_HOME", os.getenv("ANDROID_HOME", ""))
            env.setdefault("ANDROID_SDK_ROOT", env.get("ANDROID_HOME", ""))

            result = subprocess.run(
                [gradlew_path, "assembleDebug", "--no-daemon", "--stacktrace"],
                cwd=project_dir,
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )

            logs = (result.stdout + "\n" + result.stderr)[-12000:]
            apks = glob.glob(
                os.path.join(project_dir, "**", "build", "outputs", "apk", "debug", "*.apk"),
                recursive=True,
            )
            if result.returncode != 0 or not apks:
                raise RuntimeError("Build failed.\n" + logs)

            apk_path = apks[0]
            with open(apk_path, "rb") as f:
                apk_bytes = f.read()

            return {
                "status": "success",
                "apk_name": os.path.basename(apk_path),
                "apk_base64": base64.b64encode(apk_bytes).decode("utf-8"),
                "size_bytes": len(apk_bytes),
                "logs": logs[-4000:],
            }
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


class SandboxExecPlugin(Plugin):
    name = "sandbox_exec"
    description = "Run Python code in an isolated Docker container with no network access."
    permissions = ["code:execute"]
    input_schema = {"code": "string", "timeout_seconds": "integer (optional, max 60)"}

    def run(self, payload):
        code = str(payload.get("code", ""))
        if not code.strip():
            raise ValueError("code is required")
        if shutil.which("docker") is None:
            raise RuntimeError("Docker is not installed or not on PATH.")
        timeout = min(int(payload.get("timeout_seconds", 20)), 60)

        workdir = tempfile.mkdtemp(prefix="sandbox_")
        try:
            with open(os.path.join(workdir, "main.py"), "w", encoding="utf-8") as f:
                f.write(code)

            command = [
                "docker", "run", "--rm",
                "--network", "none",
                "--memory", "256m",
                "--cpus", "0.5",
                "--pids-limit", "64",
                "--read-only",
                "--tmpfs", "/tmp:size=64m",
                "-v", workdir + ":/workspace:rw",
                "-w", "/workspace",
                "python:3.11-slim",
                "python", "main.py",
            ]
            result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
            return {
                "exit_code": result.returncode,
                "stdout": result.stdout[-8000:],
                "stderr": result.stderr[-8000:],
            }
        except subprocess.TimeoutExpired:
            raise RuntimeError("Sandbox timed out after " + str(timeout) + " seconds.")
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


class GodotExportPlugin(Plugin):
    name = "godot_export"
    description = "Export a Godot 4 project ZIP to an Android APK or Web build."
    permissions = ["files:read", "files:write", "code:execute"]
    input_schema = {
        "zip_base64": "string",
        "preset": "string (Android or Web)",
        "export_name": "string (optional)",
        "timeout_seconds": "integer (optional, max 900)",
    }

    MAX_ZIP_BYTES = 300 * 1024 * 1024
    MAX_UNCOMPRESSED_BYTES = 2 * 1024 * 1024 * 1024

    def _safe_extract(self, archive, destination):
        total = 0
        root = os.path.realpath(destination)
        for member in archive.infolist():
            target = os.path.realpath(os.path.join(destination, member.filename))
            if os.path.commonpath([root, target]) != root:
                raise ValueError("Unsafe path in ZIP: " + member.filename)
            if member.is_dir():
                continue
            total += member.file_size
            if total > self.MAX_UNCOMPRESSED_BYTES:
                raise ValueError("ZIP expands beyond the 2 GB limit")
            if (member.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("Symlinks are not allowed")
        archive.extractall(destination)

    def run(self, payload):
        raw = base64.b64decode(payload.get("zip_base64", ""))
        if not raw:
            raise ValueError("zip_base64 is required")
        if len(raw) > self.MAX_ZIP_BYTES:
            raise ValueError("ZIP exceeds the 300 MB limit")

        preset = str(payload.get("preset", "Android")).strip()
        if preset not in ("Android", "Web"):
            raise ValueError("preset must be Android or Web")
        timeout = min(int(payload.get("timeout_seconds", 600)), 900)
        export_name = str(payload.get("export_name", "game")).strip() or "game"

        godot = shutil.which("godot") or shutil.which("godot4")
        if not godot:
            raise RuntimeError("Godot is not installed or not on PATH.")

        workdir = tempfile.mkdtemp(prefix="godot_export_")
        try:
            archive_path = os.path.join(workdir, "project.zip")
            with open(archive_path, "wb") as f:
                f.write(raw)

            project_dir = os.path.join(workdir, "project")
            os.makedirs(project_dir)
            with zipfile.ZipFile(archive_path) as archive:
                self._safe_extract(archive, project_dir)

            roots = [
                os.path.dirname(project_file)
                for project_file in glob.glob(os.path.join(project_dir, "**", "project.godot"), recursive=True)
            ]
            if not roots:
                raise ValueError("No project.godot found. A valid Godot 4 project is required.")

            root = roots[0]
            build_dir = os.path.join(root, "build")
            os.makedirs(build_dir, exist_ok=True)

            if preset == "Android":
                output_path = os.path.join(build_dir, export_name + ".apk")
                command = [godot, "--headless", "--path", root, "--export-debug", "Android", output_path]
                artifact_glob = "*.apk"
                mime = "application/vnd.android.package-archive"
            else:
                output_path = os.path.join(build_dir, "index.html")
                command = [godot, "--headless", "--path", root, "--export-release", "Web", output_path]
                artifact_glob = "*.html"
                mime = "text/html"

            result = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=timeout)
            logs = (result.stdout + "\n" + result.stderr)[-12000:]

            artifacts = glob.glob(os.path.join(build_dir, "**", artifact_glob), recursive=True)
            if result.returncode != 0 or not artifacts:
                raise RuntimeError("Godot export failed.\n" + logs)

            artifact_path = artifacts[0]
            with open(artifact_path, "rb") as f:
                artifact_bytes = f.read()

            return {
                "status": "success",
                "preset": preset,
                "artifact_name": os.path.basename(artifact_path),
                "artifact_base64": base64.b64encode(artifact_bytes).decode("utf-8"),
                "mime_type": mime,
                "size_bytes": len(artifact_bytes),
                "logs": logs[-4000:],
            }
        finally:
            shutil.rmtree(workdir, ignore_errors=True)


class GodotGameTemplatePlugin(Plugin):
    name = "godot_game_template"
    description = "Create a playable 3D Godot collectible game project ZIP."
    permissions = ["files:write"]
    input_schema = {
        "title": "string (optional)",
        "collectibles": "integer (optional, 3-20)",
        "player_color": "string (optional, hex)",
    }

    def run(self, payload):
        title = str(payload.get("title", "AI 3D Collector"))
        count = max(3, min(int(payload.get("collectibles", 8)), 20))
        color = str(payload.get("player_color", "#4da3ff"))

        project = f"""config_version=5

[application]
config/name="{title}"
run/main_scene="res://main.tscn"

[rendering]
renderer/rendering_method="gl_compatibility"
"""
        scene = """[gd_scene load_steps=2 format=3]

[ext_resource path="res://main.gd" type="Script" id="1"]

[node name="Main" type="Node3D"]
script = ExtResource("1")
"""
        script = f"""extends Node3D

var score := 0
var total := 0
var speed := 6.0
var jump_force := 7.0
var gravity := 20.0
var player: CharacterBody3D
var camera: Camera3D
var label: Label

func _ready() -> void:
    total = {count}
    _make_ground()
    _make_player()
    _make_camera()
    _make_ui()
    _spawn_collectibles()

func _make_ground() -> void:
    var ground := StaticBody3D.new()
    var mesh := MeshInstance3D.new()
    var box := BoxMesh.new()
    box.size = Vector3(40, 1, 40)
    mesh.mesh = box
    var mat := StandardMaterial3D.new()
    mat.albedo_color = Color(0.12, 0.15, 0.2)
    mesh.material_override = mat
    ground.add_child(mesh)
    var shape := CollisionShape3D.new()
    var box_shape := BoxShape3D.new()
    box_shape.size = Vector3(40, 1, 40)
    shape.shape = box_shape
    ground.add_child(shape)
    ground.position.y = -0.5
    add_child(ground)

func _make_player() -> void:
    player = CharacterBody3D.new()
    var mesh := MeshInstance3D.new()
    var capsule := CapsuleMesh.new()
    capsule.radius = 0.45
    capsule.height = 1.8
    mesh.mesh = capsule
    var mat := StandardMaterial3D.new()
    mat.albedo_color = Color("{color}")
    mesh.material_override = mat
    player.add_child(mesh)
    var shape := CollisionShape3D.new()
    var cap_shape := CapsuleShape3D.new()
    cap_shape.radius = 0.45
    cap_shape.height = 1.8
    shape.shape = cap_shape
    player.add_child(shape)
    player.position = Vector3(0, 1, 0)
    add_child(player)

func _make_camera() -> void:
    camera = Camera3D.new()
    add_child(camera)

func _make_ui() -> void:
    var layer := CanvasLayer.new()
    label = Label.new()
    label.position = Vector2(24, 20)
    label.add_theme_font_size_override("font_size", 28)
    label.text = "Score: 0 / " + str(total)
    layer.add_child(label)
    add_child(layer)

func _spawn_collectibles() -> void:
    for i in range(total):
        var area := Area3D.new()
        var mesh := MeshInstance3D.new()
        var sphere := SphereMesh.new()
        sphere.radius = 0.35
        sphere.height = 0.7
        mesh.mesh = sphere
        var mat := StandardMaterial3D.new()
        mat.albedo_color = Color(1.0, 0.78, 0.2)
        mat.emission_enabled = true
        mat.emission = Color(1.0, 0.55, 0.1)
        mesh.material_override = mat
        area.add_child(mesh)
        var shape := CollisionShape3D.new()
        var sphere_shape := SphereShape3D.new()
        sphere_shape.radius = 0.5
        shape.shape = sphere_shape
        area.add_child(shape)
        var angle := float(i) / float(total) * TAU
        var radius := 7.0 + float(i % 3) * 2.0
        area.position = Vector3(cos(angle) * radius, 1.0, sin(angle) * radius)
        area.body_entered.connect(_on_collect.bind(area))
        add_child(area)

func _on_collect(body: Node, area: Area3D) -> void:
    if body == player:
        area.queue_free()
        score += 1
        label.text = "Score: " + str(score) + " / " + str(total)
        if score >= total:
            label.text = "You win! Score: " + str(score)

func _physics_process(delta: float) -> void:
    if not player:
        return
    var direction := Vector3.ZERO
    if Input.is_key_pressed(KEY_W):
        direction.z -= 1
    if Input.is_key_pressed(KEY_S):
        direction.z += 1
    if Input.is_key_pressed(KEY_A):
        direction.x -= 1
    if Input.is_key_pressed(KEY_D):
        direction.x += 1
    if direction.length() > 0:
        direction = direction.normalized()

    player.velocity.x = direction.x * speed
    player.velocity.z = direction.z * speed

    if not player.is_on_floor():
        player.velocity.y -= gravity * delta
    elif Input.is_key_pressed(KEY_SPACE):
        player.velocity.y = jump_force

    player.move_and_slide()

    if player.position.y < -10:
        player.position = Vector3(0, 1, 0)
        player.velocity = Vector3.ZERO

    var target := player.position + Vector3(0, 5, 8)
    camera.position = camera.position.lerp(target, 0.12)
    camera.look_at(player.position + Vector3(0, 1, 0))
"""

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("project.godot", project)
            archive.writestr("main.tscn", scene)
            archive.writestr("main.gd", script)

        data = buffer.getvalue()
        return {
            "status": "success",
            "project_name": title,
            "zip_base64": base64.b64encode(data).decode("utf-8"),
            "size_bytes": len(data),
            "next_step": "Pass zip_base64 to godot_export with preset Android or Web.",
        }


# ------------------------------------------------------------------------------
# 5. CREATIVE PROVIDER PLUGINS (from creative_plugins.py)
# ------------------------------------------------------------------------------
class ReplicateVideoPlugin(Plugin):
    name = "video_generate"
    description = "Generate a video with a Replicate model."
    permissions = ["network:outbound", "files:write"]
    input_schema = {
        "prompt": "string",
        "model": "string (optional, owner/name)",
        "input": "object (optional)",
    }

    def run(self, payload):
        import requests
        token = os.getenv("REPLICATE_API_TOKEN")
        if not token:
            raise RuntimeError("REPLICATE_API_TOKEN is not set")
        model = payload.get("model", "stability-ai/stable-video-diffusion")
        body = dict(payload.get("input") or {})
        if payload.get("prompt"):
            body["prompt"] = payload["prompt"]

        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        response = requests.post(
            "https://api.replicate.com/v1/models/" + model + "/predictions",
            headers=headers,
            json={"input": body},
            timeout=60,
        )
        if response.status_code >= 400:
            raise RuntimeError("Replicate error: " + response.text[:500])
        prediction = response.json()

        deadline = time.time() + 600
        while time.time() < deadline:
            status = prediction.get("status")
            if status in ("succeeded", "failed", "canceled"):
                if status != "succeeded":
                    raise RuntimeError("Video generation " + status + ": " + str(prediction.get("error")))
                return {"status": status, "output": prediction.get("output")}
            time.sleep(3)
            poll = requests.get(prediction["urls"]["get"], headers=headers, timeout=30)
            poll.raise_for_status()
            prediction = poll.json()
        raise RuntimeError("Video generation timed out")


class Meshy3DPlugin(Plugin):
    name = "meshy_text_to_3d"
    description = "Generate a 3D model from text with Meshy."
    permissions = ["network:outbound", "files:write"]
    input_schema = {
        "prompt": "string",
        "art_style": "string (optional)",
        "should_remesh": "boolean (optional)",
    }

    def run(self, payload):
        import requests
        key = os.getenv("MESHY_API_KEY")
        if not key:
            raise RuntimeError("MESHY_API_KEY is not set")
        prompt = str(payload.get("prompt", "")).strip()
        if not prompt:
            raise ValueError("prompt is required")

        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
        body = {
            "mode": "preview",
            "prompt": prompt,
            "art_style": payload.get("art_style", "realistic"),
            "should_remesh": bool(payload.get("should_remesh", True)),
        }
        response = requests.post(
            "https://api.meshy.ai/openapi/v2/text-to-3d",
            headers=headers,
            json=body,
            timeout=60,
        )
        if response.status_code >= 400:
            raise RuntimeError("Meshy error: " + response.text[:500])
        task_id = response.json().get("result")
        if not task_id:
            raise RuntimeError("Meshy did not return a task id")

        deadline = time.time() + 600
        while time.time() < deadline:
            poll = requests.get(
                "https://api.meshy.ai/openapi/v2/text-to-3d/" + task_id,
                headers=headers,
                timeout=30,
            )
            poll.raise_for_status()
            data = poll.json()
            if data.get("status") == "SUCCEEDED":
                return {
                    "task_id": task_id,
                    "model_urls": data.get("model_urls", {}),
                    "thumbnail_url": data.get("thumbnail_url"),
                }
            if data.get("status") in ("FAILED", "CANCELED"):
                raise RuntimeError("Meshy task " + data.get("status"))
            time.sleep(5)
        raise RuntimeError("Meshy generation timed out")


registry = Registry()
for _plugin in [
    CalculatorPlugin(),
    WordCountPlugin(),
    JsonFormatPlugin(),
    HashPlugin(),
    TimestampPlugin(),
    AIChatPlugin(),
    TranslatePlugin(),
    WebSearchPlugin(),
    ImageGeneratePlugin(),
    TranscribePlugin(),
    TTSPlugin(),
    PDFReadPlugin(),
    BuildAPKPlugin(),
    SandboxExecPlugin(),
    GodotExportPlugin(),
    GodotGameTemplatePlugin(),
    ReplicateVideoPlugin(),
    Meshy3DPlugin(),
]:
    registry.register(_plugin)

PLUGIN_MAP = registry.plugins
ALL_PLUGINS = list(registry.plugins.values())


# ------------------------------------------------------------------------------
# 6. FASTAPI BACKEND APPLICATION (Core + Task Queue + Dashboard + OAuth + Quotas)
# ------------------------------------------------------------------------------
def create_app():
    from fastapi import APIRouter, BackgroundTasks, FastAPI, HTTPException, Request
    from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
    from pydantic import BaseModel, Field
    import requests

    try:
        from dotenv import load_dotenv
        load_dotenv()
    except ImportError:
        pass

    init_db()
    init_quota_db()
    init_oauth_db()

    app = FastAPI(title="NOVA AI Platform Core", version="1.0.0")

    class TaskRequest(BaseModel):
        plugin: str = Field(..., description="Registered plugin name")
        input: Dict[str, Any] = Field(default_factory=dict)

    class TaskResponse(BaseModel):
        id: str
        status: str

    oauth_router = APIRouter(prefix="/oauth", tags=["oauth"])

    @oauth_router.get("/{provider}/start")
    def start_oauth(provider: str, request: Request):
        if provider not in PROVIDERS:
            raise HTTPException(status_code=404, detail="Unknown provider")
        cfg = PROVIDERS[provider]
        client_id = os.getenv(cfg["client_id"])
        if not client_id:
            raise HTTPException(status_code=400, detail=cfg["client_id"] + " is not set")

        init_oauth_db()
        state = secrets.token_urlsafe(32)
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "INSERT INTO oauth_states (state, provider, created_at) VALUES (?, ?, ?)",
                (state, provider, time.time()),
            )
            conn.commit()

        callback = str(request.base_url).rstrip("/") + "/oauth/" + provider + "/callback"
        params = {
            "client_id": client_id,
            "redirect_uri": callback,
            "response_type": "code",
            "state": state,
        }
        if cfg["scopes"]:
            params["scope"] = " ".join(cfg["scopes"])
        if provider == "google":
            params["access_type"] = "offline"
            params["prompt"] = "consent"
        return RedirectResponse(cfg["auth_url"] + "?" + urlencode(params))

    @oauth_router.get("/{provider}/callback")
    def oauth_callback(provider: str, code: str, state: str, request: Request):
        if provider not in PROVIDERS:
            raise HTTPException(status_code=404, detail="Unknown provider")
        init_oauth_db()
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute("SELECT provider FROM oauth_states WHERE state=?", (state,)).fetchone()
        if not row or row[0] != provider:
            raise HTTPException(status_code=400, detail="Invalid OAuth state")

        cfg = PROVIDERS[provider]
        client_id = os.getenv(cfg["client_id"])
        client_secret = os.getenv(cfg["client_secret"])
        if not client_id or not client_secret:
            raise HTTPException(status_code=400, detail="OAuth client credentials are not set")

        callback_uri = str(request.base_url).rstrip("/") + "/oauth/" + provider + "/callback"

        if provider == "notion":
            basic = base64.b64encode((client_id + ":" + client_secret).encode()).decode()
            response = requests.post(
                cfg["token_url"],
                headers={"Authorization": "Basic " + basic, "Content-Type": "application/json"},
                json={"grant_type": "authorization_code", "code": code, "redirect_uri": callback_uri},
                timeout=30,
            )
        elif provider == "slack":
            response = requests.post(
                cfg["token_url"],
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "redirect_uri": callback_uri,
                },
                timeout=30,
            )
        else:
            response = requests.post(
                cfg["token_url"],
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "code": code,
                    "grant_type": "authorization_code",
                    "redirect_uri": callback_uri,
                },
                timeout=30,
            )

        if response.status_code >= 400:
            raise HTTPException(status_code=400, detail="Token exchange failed: " + response.text[:500])

        data = response.json()
        if provider == "slack" and not data.get("ok"):
            raise HTTPException(status_code=400, detail="Slack OAuth failed: " + str(data))
        save_token(provider, data)
        return {"status": "connected", "provider": provider}

    @oauth_router.get("/{provider}/status")
    def oauth_status(provider: str):
        token = load_token(provider)
        return {"provider": provider, "connected": bool(token)}

    @oauth_router.post("/{provider}/disconnect")
    def disconnect(provider: str):
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute("DELETE FROM oauth_tokens WHERE provider=?", (provider,))
            conn.commit()
        return {"status": "disconnected", "provider": provider}

    app.include_router(oauth_router)

    @app.middleware("http")
    async def api_key_guard(request: Request, call_next):
        active_key = os.getenv("PLATFORM_API_KEY", PLATFORM_API_KEY)
        if active_key and request.url.path not in ("/health", "/"):
            supplied = request.headers.get("x-api-key", "")
            if supplied != active_key:
                return JSONResponse(status_code=401, content={"detail": "Invalid API key"})
        return await call_next(request)

    def _subject_from_request(request: Request) -> str:
        supplied = request.headers.get("x-api-key", "")
        return subject_from_key(supplied or "anonymous")

    def execute_task(task_id: str, plugin_name: str, payload: Dict[str, Any], subject: str = "anonymous"):
        update_task(task_id, "running")
        try:
            check_quota(subject)
            result = registry.get(plugin_name).run(payload)
            record_usage(subject)
            update_task(task_id, "completed", result=result)
        except Exception as exc:
            update_task(task_id, "failed", error=str(exc))

    @app.on_event("startup")
    def startup():
        init_db()
        init_quota_db()
        init_oauth_db()

    @app.get("/health")
    def health():
        return {"status": "ok", "plugins": len(registry.plugins), "connectors": len(CONNECTORS)}

    @app.get("/plugins")
    def plugins():
        return registry.list()

    @app.get("/connectors")
    def connectors():
        return CONNECTORS

    @app.post("/tasks", response_model=TaskResponse)
    def create_task(request: TaskRequest, background: BackgroundTasks, req: Request):
        try:
            registry.get(request.plugin)
        except KeyError:
            raise HTTPException(status_code=404, detail="Unknown plugin")
        subject = _subject_from_request(req)
        task_id = str(uuid.uuid4())
        save_task(task_id, request.plugin, request.input, "queued")
        background.add_task(execute_task, task_id, request.plugin, request.input, subject)
        return TaskResponse(id=task_id, status="queued")

    @app.get("/tasks/{task_id}")
    def read_task(task_id: str):
        task = get_task(task_id)
        if not task:
            raise HTTPException(status_code=404, detail="Task not found")
        return task

    @app.get("/tasks")
    def read_tasks():
        return list_tasks()

    @app.post("/plugins/{plugin_name}/run")
    def run_plugin(plugin_name: str, payload: Dict[str, Any], req: Request):
        try:
            plugin = registry.get(plugin_name)
        except KeyError:
            raise HTTPException(status_code=404, detail="Unknown plugin")
        try:
            subject = _subject_from_request(req)
            check_quota(subject)
            result = plugin.run(payload)
            record_usage(subject)
            return {"result": result}
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/", response_class=HTMLResponse)
    def dashboard():
        rows = "".join(
            f"<tr><td>{p['name']}</td><td>{p['description']}</td><td>{', '.join(p['permissions']) or 'none'}</td></tr>"
            for p in registry.list()
        )
        connector_rows = "".join(
            f"<tr><td>{c['name']}</td><td>{c['auth']}</td><td>{', '.join(c['scopes'])}</td></tr>"
            for c in CONNECTORS
        )
        return f"""
        <html>
        <head>
          <title>NOVA AI Platform Core</title>
          <style>
            body {{ font-family: Arial, sans-serif; background:#0b0d12; color:#e8eaf0; padding:32px; }}
            h1 {{ color:#7cc4ff; }}
            table {{ border-collapse:collapse; width:100%; margin-bottom:28px; }}
            th, td {{ border:1px solid #2a3040; padding:10px; text-align:left; }}
            th {{ background:#151a24; }}
            a {{ color:#7cc4ff; }}
          </style>
        </head>
        <body>
          <h1>NOVA AI Platform Core</h1>
          <p>Plugin registry, connector registry, and background task queue are running.</p>
          <p><a href="/docs">Open API docs</a></p>
          <h2>Plugins</h2>
          <table><tr><th>Name</th><th>Description</th><th>Permissions</th></tr>{rows}</table>
          <h2>Connectors</h2>
          <table><tr><th>Name</th><th>Auth</th><th>Scopes</th></tr>{connector_rows}</table>
        </body>
        </html>
        """

    return app


try:
    app = create_app()
except ImportError:
    app = None


# ------------------------------------------------------------------------------
# 7. STREAMLIT FRONTEND UI (from platform_ui.py)
# ------------------------------------------------------------------------------
def run_streamlit_ui():
    import requests
    import streamlit as st

    st.set_page_config(page_title="NOVA AI", page_icon="assets/nova-ninja.svg", layout="wide", initial_sidebar_state="expanded")

    st.markdown("""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&family=Space+Grotesk:wght@500;600;700&display=swap');
    :root { --nova-bg:#080b14; --nova-panel:#111827; --nova-line:#263247; --nova-cyan:#66e3ff; --nova-violet:#a78bfa; }
    .stApp { background: radial-gradient(circle at 82% 8%, #20204b 0, transparent 30%), linear-gradient(135deg,#080b14 0%,#0c1221 55%,#10152a 100%); color:#eef5ff; }
    html, body, [class*="css"] { font-family:'Inter',sans-serif; }
    h1,h2,h3 { font-family:'Space Grotesk',sans-serif; letter-spacing:-.03em; }
    h1 { font-size:3.2rem !important; background:linear-gradient(90deg,#fff,var(--nova-cyan),var(--nova-violet)); -webkit-background-clip:text; color:transparent; }
    [data-testid="stSidebar"] { background:rgba(9,13,25,.92); border-right:1px solid var(--nova-line); }
    [data-testid="stMetric"] { background:rgba(17,24,39,.75); border:1px solid var(--nova-line); padding:16px; border-radius:16px; }
    .nova-hero { padding:28px 30px; border:1px solid #2d3b58; border-radius:24px; background:linear-gradient(120deg,rgba(22,35,60,.92),rgba(28,18,65,.7)); box-shadow:0 18px 60px rgba(0,0,0,.25); }
    .nova-kicker { color:var(--nova-cyan); text-transform:uppercase; letter-spacing:.18em; font-size:.72rem; font-weight:800; }
    .nova-badge { display:inline-block; padding:6px 10px; border-radius:999px; background:rgba(102,227,255,.12); color:var(--nova-cyan); border:1px solid rgba(102,227,255,.35); font-size:.76rem; }
    div.stButton > button { border-radius:12px; border:1px solid #3b4c70; background:linear-gradient(135deg,#253451,#44307f); color:white; font-weight:700; }
    </style>
    """, unsafe_allow_html=True)

    DEFAULT_API = "http://127.0.0.1:8000"

    with st.sidebar:
        st.markdown("<div class='nova-kicker'>NOVA AI // COMMAND DECK</div>", unsafe_allow_html=True)
        st.image("assets/nova-ninja.svg", width=82)
        st.header("Connection")
        api_url = st.text_input("Backend URL", DEFAULT_API).rstrip("/")
        api_key = st.text_input("API key (optional)", type="password")
        headers = {"X-API-Key": api_key} if api_key else {}

        try:
            health = requests.get(api_url + "/health", headers=headers, timeout=5).json()
            st.success("Backend online")
            st.caption(f"Plugins: {health.get('plugins')} | Connectors: {health.get('connectors')}")
        except Exception:
            st.error("Backend offline")
            st.caption("Start it with: uvicorn nova_ai:app --reload")

        st.divider()
        st.caption("Updater")
        if UPDATE_FEED:
            try:
                remote = requests.get(UPDATE_FEED, timeout=5).json()
                st.info(f"Latest release: {remote.get('version', 'unknown')}")
                if remote.get("version", APP_VERSION) != APP_VERSION:
                    st.link_button("Open latest release", remote.get("url", UPDATE_FEED))
            except Exception:
                st.caption("Update feed unavailable")
        else:
            st.caption("Set NOVA_UPDATE_FEED to enable release checks.")

    st.markdown("<div class='nova-hero'><div class='nova-kicker'>NINJA INTELLIGENCE PLATFORM</div><h1>NOVA AI</h1><p>One command deck for thinking, creating, searching, and shipping.</p><span class='nova-badge'>v" + APP_VERSION + " • High-fidelity workspace</span></div>", unsafe_allow_html=True)
    st.write("")
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Platform", "ONLINE" if 'health' in locals() else "LOCAL")
    m2.metric("Plugins", health.get('plugins', 0) if 'health' in locals() else "—")
    m3.metric("Connectors", health.get('connectors', 0) if 'health' in locals() else "—")
    m4.metric("Release", APP_VERSION)

    def run_plugin(name, payload, timeout=120):
        response = requests.post(
            api_url + "/plugins/" + name + "/run",
            json=payload,
            headers=headers,
            timeout=timeout,
        )
        response.raise_for_status()
        return response.json().get("result", response.json())

    def submit_task(name, payload):
        response = requests.post(
            api_url + "/tasks",
            json={"plugin": name, "input": payload},
            headers=headers,
            timeout=30,
        )
        response.raise_for_status()
        return response.json()

    def wait_for_task(task_id, timeout=900):
        deadline = time.time() + timeout
        placeholder = st.empty()
        while time.time() < deadline:
            response = requests.get(api_url + "/tasks/" + task_id, headers=headers, timeout=30)
            response.raise_for_status()
            task = response.json()
            placeholder.info(f"Status: {task['status']}")
            if task["status"] in ("completed", "failed"):
                return task
            time.sleep(2)
        raise TimeoutError("Task did not finish in time.")

    chat_tab, translate_tab, search_tab, image_tab, voice_tab, pdf_tab, apk_tab, system_tab = st.tabs(
        ["💬 Chat", "🌐 Translate", "🔎 Search", "🎨 Image", "🎙 Voice", "📄 PDF", "📱 APK", "⚙ System"]
    )

    with chat_tab:
        st.subheader("Chat")
        prompt = st.text_area("Message", height=140, key="chat_prompt")
        system = st.text_input("System instruction", "You are a helpful assistant.")
        if st.button("Send", type="primary"):
            if not prompt.strip():
                st.warning("Enter a message.")
            else:
                try:
                    with st.spinner("Thinking..."):
                        result = run_plugin("ai_chat", {"prompt": prompt, "system": system})
                    st.markdown(result.get("answer", ""))
                except Exception as e:
                    st.error(str(e))

    with translate_tab:
        st.subheader("Translate")
        text = st.text_area("Text", height=140, key="translate_text")
        target = st.selectbox(
            "Target language",
            ["Tamil", "English", "Hindi", "Telugu", "Malayalam", "Kannada",
             "Bengali", "Marathi", "French", "Spanish", "Japanese", "Arabic"],
        )
        if st.button("Translate", type="primary"):
            if not text.strip():
                st.warning("Enter text.")
            else:
                try:
                    with st.spinner("Translating..."):
                        result = run_plugin("translate", {"text": text, "target_language": target})
                    st.text_area("Translation", result.get("translation", ""), height=180)
                except Exception as e:
                    st.error(str(e))

    with search_tab:
        st.subheader("Web search")
        query = st.text_input("Search query")
        if st.button("Search", type="primary"):
            if not query.strip():
                st.warning("Enter a query.")
            else:
                try:
                    with st.spinner("Searching..."):
                        result = run_plugin("web_search", {"query": query, "max_results": 6})
                    for item in result.get("results", []):
                        st.markdown(f"**[{item.get('title')}]({item.get('url')})**")
                        st.caption(item.get("snippet", ""))
                except Exception as e:
                    st.error(str(e))

    with image_tab:
        st.subheader("Image generation")
        image_prompt = st.text_area("Describe the image", height=120, key="image_prompt")
        size = st.selectbox("Size", ["1024x1024", "1024x1536", "1536x1024"])
        if st.button("Generate image", type="primary"):
            if not image_prompt.strip():
                st.warning("Enter a prompt.")
            else:
                try:
                    with st.spinner("Generating..."):
                        result = run_plugin("image_generate", {"prompt": image_prompt, "size": size}, timeout=300)
                    if result.get("image_base64"):
                        image_bytes = base64.b64decode(result["image_base64"])
                        st.image(image_bytes)
                        st.download_button("Download image", image_bytes, "generated.png", "image/png")
                    elif result.get("image_url"):
                        st.image(result["image_url"])
                except Exception as e:
                    st.error(str(e))

    with voice_tab:
        st.subheader("Voice")
        audio = st.audio_input("Record audio")
        uploaded = st.file_uploader("Or upload audio", type=["wav", "mp3", "m4a", "webm", "ogg"], key="audio")
        source = audio or uploaded
        if st.button("Transcribe", type="primary"):
            if not source:
                st.warning("Record or upload audio.")
            else:
                try:
                    encoded = base64.b64encode(source.getvalue()).decode("utf-8")
                    with st.spinner("Transcribing..."):
                        result = run_plugin("transcribe", {"audio_base64": encoded, "filename": getattr(source, "name", "audio.wav")})
                    st.text_area("Transcript", result.get("transcript", ""), height=160)
                except Exception as e:
                    st.error(str(e))

        st.divider()
        speech_text = st.text_area("Text to speak", height=120)
        voice = st.selectbox("Voice", ["alloy", "echo", "fable", "onyx", "nova", "shimmer"])
        if st.button("Generate speech"):
            if not speech_text.strip():
                st.warning("Enter text.")
            else:
                try:
                    with st.spinner("Generating audio..."):
                        result = run_plugin("text_to_speech", {"text": speech_text, "voice": voice})
                    audio_bytes = base64.b64decode(result["audio_base64"])
                    st.audio(audio_bytes, format="audio/mp3")
                    st.download_button("Download MP3", audio_bytes, "speech.mp3", "audio/mpeg")
                except Exception as e:
                    st.error(str(e))

    with pdf_tab:
        st.subheader("PDF reader")
        pdf = st.file_uploader("Upload a PDF", type=["pdf"])
        max_pages = st.number_input("Pages to read", min_value=1, max_value=200, value=20)
        if st.button("Extract text", type="primary"):
            if not pdf:
                st.warning("Upload a PDF.")
            else:
                try:
                    encoded = base64.b64encode(pdf.getvalue()).decode("utf-8")
                    with st.spinner("Reading..."):
                        result = run_plugin("pdf_read", {"pdf_base64": encoded, "max_pages": int(max_pages)})
                    st.caption(f"Pages in document: {result.get('page_count')}")
                    st.text_area("Extracted text", result.get("text", ""), height=400)
                except Exception as e:
                    st.error(str(e))

    with apk_tab:
        st.subheader("Build Android APK")
        st.caption("Upload an Android Gradle project ZIP. Arbitrary ZIP files cannot become APKs.")
        project = st.file_uploader("Android project ZIP", type=["zip"])
        timeout = st.slider("Build timeout (seconds)", 120, 900, 600, 60)

        if st.button("Build APK", type="primary"):
            if not project:
                st.warning("Upload a project ZIP.")
            else:
                try:
                    encoded = base64.b64encode(project.getvalue()).decode("utf-8")
                    with st.spinner("Queueing build..."):
                        task = submit_task("build_apk", {"zip_base64": encoded, "timeout_seconds": timeout})
                    result = wait_for_task(task["id"], timeout + 120)
                    if result["status"] == "failed":
                        st.error(result.get("error", "Build failed"))
                    else:
                        data = result.get("result", {})
                        apk_bytes = base64.b64decode(data["apk_base64"])
                        st.success(f"Built {data['apk_name']} ({data['size_bytes']} bytes)")
                        st.download_button("Download APK", apk_bytes, data["apk_name"], "application/vnd.android.package-archive")
                        with st.expander("Build logs"):
                            st.code(data.get("logs", ""))
                except Exception as e:
                    st.error(str(e))

    with system_tab:
        st.subheader("Plugins and connectors")
        try:
            plugins = requests.get(api_url + "/plugins", headers=headers, timeout=10).json()
            connectors = requests.get(api_url + "/connectors", headers=headers, timeout=10).json()
            st.markdown("### Plugins")
            for plugin in plugins:
                with st.expander(plugin["name"]):
                    st.write(plugin["description"])
                    st.caption("Permissions: " + (", ".join(plugin["permissions"]) or "none"))
            st.markdown("### Connectors")
            for connector in connectors:
                st.write(f"**{connector['name']}** — {connector['auth']} — {', '.join(connector['scopes'])}")
        except Exception as e:
            st.error(str(e))


# ------------------------------------------------------------------------------
# 8. LoRA FINE-TUNING WORKER (from finetune_lora.py)
# ------------------------------------------------------------------------------
def load_jsonl(path):
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip():
                rows.append(json.loads(line))
    return rows


def format_example(example):
    if "messages" in example:
        parts = [m["role"] + ": " + m["content"] for m in example["messages"]]
        return "\n".join(parts)
    if "instruction" in example:
        output = example.get("output", example.get("response", ""))
        return "Instruction: " + example["instruction"] + "\nAnswer: " + output
    return example.get("text", "")


def run_finetune(argv=None):
    parser = argparse.ArgumentParser(description="NOVA AI LoRA Fine-Tuning Worker")
    parser.add_argument("--model", default="Qwen/Qwen2.5-0.5B")
    parser.add_argument("--data", required=True)
    parser.add_argument("--output", default="lora_adapter")
    parser.add_argument("--epochs", type=int, default=1)
    parser.add_argument("--batch-size", type=int, default=1)
    parser.add_argument("--learning-rate", type=float, default=2e-4)
    args = parser.parse_args(argv)

    import torch
    from datasets import Dataset
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForCausalLM, AutoTokenizer, TrainingArguments, Trainer

    rows = load_jsonl(args.data)
    texts = [format_example(row) for row in rows]
    dataset = Dataset.from_dict({"text": texts})

    tokenizer = AutoTokenizer.from_pretrained(args.model)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    def tokenize(batch):
        result = tokenizer(batch["text"], truncation=True, max_length=1024, padding="max_length")
        result["labels"] = result["input_ids"].copy()
        return result

    tokenized = dataset.map(tokenize, batched=True, remove_columns=["text"])

    model = AutoModelForCausalLM.from_pretrained(
        args.model,
        torch_dtype=torch.float16 if torch.cuda.is_available() else torch.float32,
        device_map="auto" if torch.cuda.is_available() else None,
    )
    config = LoraConfig(
        r=16,
        lora_alpha=32,
        target_modules=["q_proj", "v_proj"],
        lora_dropout=0.05,
        bias="none",
        task_type="CAUSAL_LM",
    )
    model = get_peft_model(model, config)

    training = TrainingArguments(
        output_dir=args.output,
        num_train_epochs=args.epochs,
        per_device_train_batch_size=args.batch_size,
        learning_rate=args.learning_rate,
        logging_steps=10,
        save_strategy="epoch",
        report_to="none",
    )
    trainer = Trainer(model=model, args=training, train_dataset=tokenized)
    trainer.train()
    model.save_pretrained(args.output)
    tokenizer.save_pretrained(args.output)
    print("Saved adapter to " + os.path.abspath(args.output))


# ------------------------------------------------------------------------------
# 9. EMBEDDED CONFIG FILES
# ------------------------------------------------------------------------------
EMBEDDED_CONFIGS = {
    ".env.example": """OPENAI_API_KEY=
PLATFORM_API_KEY=
MESHY_API_KEY=
REPLICATE_API_TOKEN=
GOOGLE_CLIENT_ID=
GOOGLE_CLIENT_SECRET=
NOTION_CLIENT_ID=
NOTION_CLIENT_SECRET=
SLACK_CLIENT_ID=
SLACK_CLIENT_SECRET=
""",
    "requirements.txt": """fastapi
uvicorn
streamlit
openai
python-dotenv
duckduckgo-search
pypdf
requests
""",
    "Dockerfile": """FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
EXPOSE 8000
CMD ["uvicorn", "nova_ai:app", "--host", "0.0.0.0", "--port", "8000"]
""",
    "docker-compose.yml": """services:
  api:
    build: .
    ports:
      - "8000:8000"
    environment:
      - OPENAI_API_KEY=${OPENAI_API_KEY}
      - PLATFORM_API_KEY=${PLATFORM_API_KEY}
      - MESHY_API_KEY=${MESHY_API_KEY}
      - REPLICATE_API_TOKEN=${REPLICATE_API_TOKEN}
    volumes:
      - platform_data:/app/data

  ui:
    build: .
    command: streamlit run nova_ai.py --server.address 0.0.0.0 --server.port 8501 -- ui
    ports:
      - "8501:8501"
    environment:
      - OPENAI_API_KEY=${OPENAI_API_KEY}
    depends_on:
      - api

volumes:
  platform_data:
""",
    "README.md": """# NOVA AI Platform

Complete single-file bundle from ai_platform_bundle.zip.

## Quick start

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn nova_ai:app --reload
```

In a second terminal:

```bash
streamlit run nova_ai.py -- ui
```
""",
}


def extract_configs(out_dir="."):
    os.makedirs(out_dir, exist_ok=True)
    for filename, content in EMBEDDED_CONFIGS.items():
        path = os.path.join(out_dir, filename)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        print(f"Extracted {path}")


# ------------------------------------------------------------------------------
# 10. CLI ENTRYPOINT
# ------------------------------------------------------------------------------
def main():
    if len(sys.argv) < 2:
        print("NOVA AI - Complete Single-File Platform")
        print("Commands:")
        print("  python nova_ai.py api              -> Run FastAPI server")
        print("  streamlit run nova_ai.py -- ui     -> Run Streamlit UI")
        print("  python nova_ai.py finetune [args]  -> Run LoRA fine-tuning")
        print("  python nova_ai.py extract-configs  -> Extract .env.example, requirements.txt, Dockerfile, etc.")
        return

    cmd = sys.argv[1]
    if cmd == "api":
        import uvicorn
        uvicorn.run("nova_ai:app", host="0.0.0.0", port=8000, reload=True)
    elif cmd == "ui":
        run_streamlit_ui()
    elif cmd == "finetune":
        run_finetune(sys.argv[2:])
    elif cmd == "extract-configs":
        extract_configs()
    else:
        print(f"Unknown command: {cmd}")


if __name__ == "__main__":
    main()
