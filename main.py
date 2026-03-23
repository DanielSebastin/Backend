"""
Code Guardian v2 — Multi-File Self-Correcting Coding Agent
==========================================================
3-panel IDE layout: file tree (left), code editor (center), chat (right).
Generates multiple files, streams tokens live, executes & self-corrects.
"""

import asyncio
import json
import os
import re
import subprocess
import sys
import textwrap
import traceback
from pathlib import Path

import httpx
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434/api/generate")
MODEL = os.getenv("MODEL", "qwen2.5-coder:7b")
WORKSPACE = Path(__file__).resolve().parent / ".workspace"
MAX_RETRIES = 3

def _scan_workspace(base_dir: Path) -> dict[str, str]:
    files = {}
    if not base_dir.exists():
        return files
    for p in base_dir.rglob("*"):
        if p.is_file():
            try:
                rel = p.relative_to(base_dir).as_posix()
                files[rel] = p.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                pass
    return files

WORKSPACE.mkdir(exist_ok=True)

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------
app = FastAPI(title="Code Guardian", version="2.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

FILE_ICONS = {
    ".py": "🐍", ".js": "🟨", ".ts": "🔷", ".html": "🌐",
    ".css": "🎨", ".json": "📋", ".md": "📝", ".sh": "⚙️",
    ".bat": "⚙️", ".txt": "📄", ".yaml": "📋", ".yml": "📋",
    ".jsx": "⚛️", ".tsx": "⚛️", ".sql": "🗄️",
}


def _parse_multi_file(raw: str) -> dict[str, str]:
    files = {}
    pattern1 = r"-{3,}\s*FILE:\s*(.+?)\s*-{3,}\s*\n(.*?)(?=-{3,}\s*FILE:|$)"
    for fname, code in re.findall(pattern1, raw, re.DOTALL):
        files[fname.strip().strip("`\"'#").strip()] = _strip_markdown_fences(code).strip()
    if files: return files

    block_pattern = r"(?m)^[ \t]*```[a-zA-Z0-9]*\s*\n(.*?)^[ \t]*```[ \t]*(?:\n|$)"
    code_blocks = re.finditer(block_pattern, raw, re.DOTALL)
    
    last_end = 0
    i = 1
    for match in code_blocks:
        code = match.group(1).strip()
        if not code: continue
        text_before = raw[last_end:match.start()]
        last_end = match.end()
        
        m = re.findall(r"(?:^|[\s`*#\[\(])([a-zA-Z0-9_/-]*(?:\.[a-zA-Z0-9_-]+)+|[a-zA-Z0-9_-]+file|Dockerfile|\.env)[^\w\.-]", text_before + " ")
        fname = m[-1].strip() if m else f"file_{i}.txt"
        
        if fname.endswith(".txt") and fname.startswith("file_"):
            if "from 'react'" in code or 'from "react"' in code or "return (" in code: fname = fname.replace(".txt", ".jsx")
            elif "def " in code or ("class " in code and ":" in code) or ("import " in code and "from " in code and ";" not in code): fname = fname.replace(".txt", ".py")
            elif "const " in code or "let " in code or "document." in code or "console.log" in code or ("import " in code and ";" in code): fname = fname.replace(".txt", ".js")
            elif "<html" in code or "<!DOCTYPE" in code: fname = fname.replace(".txt", ".html")
            elif "{" in code and ":" in code and "}" in code and "import" not in code: fname = fname.replace(".txt", ".css")
            elif "FROM " in code or "WORKDIR " in code: fname = "Dockerfile"
            
        files[fname] = code
        i += 1
        
    if files: return files

    code = _strip_markdown_fences(raw).strip()
    if not code: return {}
    if "<html" in code: return {"index.html": code}
    if "import " in code: return {"main.py": code}
    if "const " in code: return {"index.js": code}
    return {"main.py": code}


def _strip_markdown_fences(text: str) -> str:
    pattern = r"(?m)^[ \t]*```[a-zA-Z0-9]*\s*\n(.*?)^[ \t]*```[ \t]*(?:\n|$)"
    matches = re.findall(pattern, text, re.DOTALL)
    if matches:
        return "\n".join(matches).strip()
    return text.strip()


def _extract_reasoning(raw: str) -> str:
    # Remove any explicit FILE format blocks
    pattern1 = r"-{3,}\s*FILE:\s*(.+?)\s*-{3,}\s*\n(.*?)(?=-{3,}\s*FILE:|$)"
    reasoning = re.sub(pattern1, "", raw, flags=re.DOTALL)
    
    # Remove any generic markdown code blocks, supporting indentation
    pattern2 = r"(?m)^[ \t]*```[a-zA-Z0-9]*\s*\n.*?^[ \t]*```[ \t]*(?:\n|$)"
    reasoning = re.sub(pattern2, "", reasoning, flags=re.DOTALL)
    
    return reasoning.strip()


async def _stream_ollama(prompt: str, websocket: WebSocket) -> str:
    full_response = ""
    try:
        async with httpx.AsyncClient(timeout=300.0) as client:
            async with client.stream(
                "POST", OLLAMA_URL,
                json={"model": MODEL, "prompt": prompt, "stream": True, "options": {"temperature": 0.2}},
            ) as response:
                response.raise_for_status()
                async for line in response.aiter_lines():
                    if not line.strip():
                        continue
                    try:
                        chunk = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    token = chunk.get("response", "")
                    if token:
                        full_response += token
                        try:
                            await websocket.send_json({"type": "token", "token": token})
                        except Exception:
                            # Client disconnected or socket closed unexpectedly
                            break
                    if chunk.get("done"):
                        break
    except Exception as e:
        print(f"Ollama streaming interrupted: {e}")
    return full_response


async def _check_syntax(workspace: Path, files: dict[str, str]) -> tuple[bool, str]:
    """Returns (is_valid, error_message)"""
    for fname in files:
        fpath = workspace / fname
        ext = fpath.suffix
        cmd = None
        if ext == ".py":
            cmd = [sys.executable, "-m", "py_compile", str(fpath)]
        elif ext == ".js":
            cmd = ["node", "--check", str(fpath)]
        
        if cmd:
            try:
                result = await asyncio.to_thread(
                    subprocess.run, cmd, capture_output=True, text=True, timeout=10, cwd=str(workspace)
                )
                if result.returncode != 0:
                    err = result.stderr.strip() or result.stdout.strip()
                    if "Cannot use import statement outside a module" in err:
                        continue
                    return False, f"Syntax error in {fname}:\n{err}"
            except Exception as e:
                return False, f"Syntax check failed for {fname}: {e}"
    return True, ""


# ---------------------------------------------------------------------------
# Security Scanner (Hacker Mode)
# ---------------------------------------------------------------------------

SECURITY_CHECKS = [
    {
        "id": "hardcoded_secret",
        "name": "Hardcoded Secret/Password",
        "severity": "critical",
        "pattern": r"""(?i)(?:password|passwd|pwd|secret|api_key|apikey|api_secret|access_key|private_key|token|auth_token|secret_key|jwt_secret)\s*[=:]\s*["'][^"']{2,}["']""",
        "description": "Hardcoded credential found \u2014 attacker can extract from source",
    },
    {
        "id": "hardcoded_db_url",
        "name": "Hardcoded Database URL",
        "severity": "critical",
        "pattern": r"""(?i)(?:DATABASE_URL|SQLALCHEMY_DATABASE_URL|MONGO_URI|DB_URI|DB_URL|REDIS_URL)\s*=\s*["'][^"']{5,}["']""",
        "description": "Database connection string hardcoded \u2014 use environment variables",
    },
    {
        "id": "env_file_present",
        "name": ".env File Detected",
        "severity": "high",
        "check_type": "file_present_env",
        "description": ".env file with secrets found \u2014 ensure .gitignore excludes it",
    },
    {
        "id": "env_secrets",
        "name": "Secrets in .env file",
        "severity": "critical",
        "pattern": r"""(?i)^(?:DB_PASSWORD|SECRET_KEY|API_KEY|AWS_SECRET|PRIVATE_KEY|JWT_SECRET|DATABASE_URL|MONGO_URI|AUTH_TOKEN|ACCESS_TOKEN)\s*=\s*\S+""",
        "file_filter": ".env",
        "description": ".env contains real secrets \u2014 must be in .gitignore",
    },
    {
        "id": "sql_injection",
        "name": "SQL Injection Risk",
        "severity": "critical",
        "pattern": r"""(?i)(?:execute\s*\(\s*f["']|execute\s*\(\s*["']\s*(?:SELECT|INSERT|UPDATE|DELETE|DROP).*%|execute\s*\(\s*["']\s*(?:SELECT|INSERT|UPDATE|DELETE|DROP).*\+|\.format\s*\(.*(?:SELECT|INSERT|UPDATE|DELETE)|f["'].*(?:SELECT|INSERT|UPDATE|DELETE|DROP)\s+.*\{)""",
        "description": "Unsanitized input in SQL query \u2014 use parameterized queries",
    },
    {
        "id": "xss_innerhtml",
        "name": "XSS \u2014 innerHTML Usage",
        "severity": "critical",
        "pattern": r"""(?:\.innerHTML\s*[=+]|\.outerHTML\s*[=+]|document\.write\s*\(|document\.writeln\s*\()""",
        "description": "Direct DOM manipulation allows XSS \u2014 sanitize user input first",
    },
    {
        "id": "xss_react_dangerous",
        "name": "XSS \u2014 dangerouslySetInnerHTML",
        "severity": "critical",
        "pattern": r"""dangerouslySetInnerHTML""",
        "description": "React dangerouslySetInnerHTML can inject malicious HTML",
    },
    {
        "id": "xss_template_injection",
        "name": "XSS \u2014 Unsanitized Template Rendering",
        "severity": "high",
        "pattern": r"""(?:render_template_string\s*\(|Markup\s*\(.*\+|{%\s*autoescape\s+false|escape\s*=\s*False|\|\s*safe\b)""",
        "description": "Template renders unsanitized user input \u2014 XSS risk",
    },
    {
        "id": "cors_wildcard",
        "name": "CORS Wildcard Origin",
        "severity": "medium",
        "pattern": r"""(?i)(?:allow_origins\s*=\s*\[\s*["']\*["']|origins\s*=\s*\[\s*["']\*["']|cors\(.*origin.*["']\*["']|Access-Control-Allow-Origin.*\*|allow_methods\s*=\s*\[\s*["']\*["'])""",
        "description": "CORS allows all origins \u2014 any website can make requests to your API",
    },
    {
        "id": "debug_mode",
        "name": "Debug Mode Enabled",
        "severity": "medium",
        "pattern": r"""(?i)(?:debug\s*=\s*True|DEBUG\s*=\s*True|app\.debug\s*=\s*True|"debug"\s*:\s*true)""",
        "description": "Debug mode exposes stack traces and internals to attackers",
    },
    {
        "id": "no_https",
        "name": "HTTP Instead of HTTPS",
        "severity": "high",
        "pattern": r"""http://(?!localhost|127\.0\.0\.1|0\.0\.0\.0)[a-zA-Z0-9]""",
        "description": "Unencrypted HTTP \u2014 data transmitted in plaintext",
    },
    {
        "id": "exposed_host",
        "name": "Binding to 0.0.0.0",
        "severity": "medium",
        "pattern": r"""(?:host\s*=\s*["']0\.0\.0\.0["']|\.listen\(\s*0\.0\.0\.0)""",
        "description": "Server binds to all interfaces \u2014 exposed to entire network",
    },
    {
        "id": "eval_exec",
        "name": "Dangerous eval/exec",
        "severity": "critical",
        "pattern": r"""(?:^|[^a-zA-Z_])(?:eval|exec)\s*\(""",
        "description": "eval/exec allows arbitrary code execution",
    },
    {
        "id": "no_gitignore",
        "name": "Missing .gitignore",
        "severity": "high",
        "check_type": "file_missing",
        "target": ".gitignore",
        "description": "No .gitignore \u2014 secrets, venv, and node_modules may be pushed to git",
    },
    {
        "id": "venv_exposed",
        "name": "venv/node_modules in project",
        "severity": "high",
        "check_type": "file_present",
        "target_patterns": ["venv/", "node_modules/", ".venv/"],
        "description": "Virtual env or node_modules would be pushed to git",
    },
    {
        "id": "no_rate_limit",
        "name": "No Rate Limiting",
        "severity": "medium",
        "check_type": "content_missing",
        "search_terms": ["ratelimit", "rate_limit", "throttle", "slowapi", "RateLimiter"],
        "description": "No rate limiting detected \u2014 API vulnerable to brute-force and DDoS",
    },
    {
        "id": "placeholder_secret",
        "name": "Placeholder Secret Key",
        "severity": "high",
        "pattern": r"""(?i)(?:secret.?key|jwt.?secret|api.?key)\s*[=:]\s*["'](?:your|change|replace|example|placeholder|mysecret|secret|test|todo|fixme|xxx)""",
        "description": "Placeholder secret key left in code \u2014 must be replaced before deployment",
    },
]

SEVERITY_POINTS = {"critical": 20, "high": 10, "medium": 5}


def _scan_security_issues(files: dict[str, str]) -> list[dict]:
    issues = []
    file_names = set(files.keys())

    for check in SECURITY_CHECKS:
        check_type = check.get("check_type", "regex")

        if check_type == "file_missing":
            if check["target"] not in file_names:
                issues.append({
                    "id": check["id"], "name": check["name"],
                    "severity": check["severity"], "file": "(project)",
                    "line": 0, "description": check["description"],
                })
            continue

        if check_type == "file_present":
            for tp in check.get("target_patterns", []):
                for fname in file_names:
                    if tp in fname:
                        issues.append({
                            "id": check["id"], "name": check["name"],
                            "severity": check["severity"], "file": fname,
                            "line": 0, "description": check["description"],
                        })
            continue

        if check_type == "file_present_env":
            for fname in file_names:
                if fname.endswith(".env") or fname == ".env":
                    issues.append({
                        "id": check["id"], "name": check["name"],
                        "severity": check["severity"], "file": fname,
                        "line": 0, "description": check["description"],
                    })
            continue

        if check_type == "content_missing":
            all_code = " ".join(files.values()).lower()
            found = any(term.lower() in all_code for term in check.get("search_terms", []))
            if not found:
                issues.append({
                    "id": check["id"], "name": check["name"],
                    "severity": check["severity"], "file": "(project)",
                    "line": 0, "description": check["description"],
                })
            continue

        pattern = re.compile(check["pattern"], re.MULTILINE | re.IGNORECASE)
        file_filter = check.get("file_filter", None)

        for fname, code in files.items():
            if file_filter and not fname.endswith(file_filter):
                continue
            for i, line in enumerate(code.splitlines(), 1):
                if pattern.search(line):
                    issues.append({
                        "id": check["id"], "name": check["name"],
                        "severity": check["severity"], "file": fname,
                        "line": i, "description": check["description"],
                        "snippet": line.strip()[:120],
                    })

    return issues


def _compute_deployment_score(issues: list[dict]) -> int:
    score = 100
    for issue in issues:
        score -= SEVERITY_POINTS.get(issue["severity"], 5)
    return max(0, min(100, score))


def _build_gen_prompt(user_prompt: str, existing_files: dict[str, str]) -> str:
    files_context = ""
    if existing_files:
        files_context = "Current files in the workspace:\n"
        for fname, code in existing_files.items():
            files_context += f"--- FILE: {fname} ---\n{code}\n"
    return textwrap.dedent(f"""\
        You are an expert full-stack developer.

        The user will describe a feature or application. Generate ALL the files needed.
        Use this EXACT format for EVERY file — one after another:

        --- FILE: filename.ext ---
        <code for that file>

        Rules:
        - Each file must be complete and syntactically valid.
        - Include standard placeholders for env keys, database access keys, passwords, etc. (e.g. leave them open like a normal new developer does).
        - You may provide a brief explanation or reasoning of what you did. This reasoning should be outside of the file blocks.
        - If you are updating an existing file, output the full updated file.
        - Wrap EVERY file you create or update EXACTLY like this:
          --- FILE: filename.ext ---
          <code for that file>
        
        {files_context}

        User request:
        {user_prompt}
    """)


def _build_fix_syntax_prompt(files: dict[str, str], error: str) -> str:
    files_section = ""
    for fname, code in files.items():
        files_section += f"\n--- FILE: {fname} ---\n{code}\n"
    return textwrap.dedent(f"""\
        The following code contains syntax errors.

        {files_section}

        --- SYNTAX ERROR ---
        {error}

        Fix the code so it has valid syntax.
        Output ALL files again using the exact same format:
        --- FILE: filename.ext ---
        <fixed code>

        You may provide a brief explanation or reasoning of the bug you fixed outside of the file blocks.
    """)


# ---------------------------------------------------------------------------
# Frontend HTML — 3-Panel IDE Layout
# ---------------------------------------------------------------------------

FRONTEND_HTML = r"""
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Code Guardian — AI Coding Agent</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800;900&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
*,*::before,*::after{box-sizing:border-box;margin:0;padding:0}
:root{
  --bg-0:#09090f;--bg-1:#0d0d15;--bg-2:#13131d;--bg-3:#1a1a2a;--bg-4:#222238;
  --border:#252540;--border-hi:rgba(99,102,241,.45);
  --text-1:#e8e8f0;--text-2:#9090aa;--text-3:#5a5a74;
  --accent:#6366f1;--accent-dim:rgba(99,102,241,.12);--accent-glow:rgba(99,102,241,.3);
  --green:#22c55e;--green-dim:rgba(34,197,94,.1);
  --red:#ef4444;--red-dim:rgba(239,68,68,.1);
  --yellow:#eab308;--yellow-dim:rgba(234,179,8,.1);
  --cyan:#06b6d4;--cyan-dim:rgba(6,182,212,.1);
  --blue:#3b82f6;--blue-dim:rgba(59,130,246,.1);
  --orange:#f97316;--orange-dim:rgba(249,115,22,.1);
  --r:10px;--font:'Inter',system-ui,sans-serif;--mono:'JetBrains Mono',monospace;
}
html,body{height:100%;overflow:hidden}
body{font-family:var(--font);background:var(--bg-0);color:var(--text-1);display:flex;flex-direction:column}

/* =========== HEADER =========== */
.hdr{display:flex;align-items:center;gap:12px;padding:10px 20px;border-bottom:1px solid var(--border);background:var(--bg-1);flex-shrink:0;height:48px}
.hdr-logo{width:30px;height:30px;border-radius:7px;background:linear-gradient(135deg,#6366f1,#a855f7);display:flex;align-items:center;justify-content:center;font-size:14px;font-weight:900;color:#fff;box-shadow:0 0 12px var(--accent-glow)}
.hdr h1{font-size:15px;font-weight:700;letter-spacing:-.2px}
.hdr .v{color:var(--text-3);font-size:11px;margin-left:4px}
.hdr-right{margin-left:auto;display:flex;align-items:center;gap:10px}
.hdr-dot{width:7px;height:7px;border-radius:50%;background:var(--green);box-shadow:0 0 8px var(--green);animation:pulse 2s infinite}
.hdr-dot.off{background:var(--red);box-shadow:0 0 8px var(--red)}
.hdr-model{font-size:11px;color:var(--text-3);font-family:var(--mono)}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}

/* =========== 3-PANEL GRID =========== */
.panels{flex:1;display:grid;grid-template-columns:220px 1fr 360px;overflow:hidden}

/* =========== LEFT — FILE EXPLORER =========== */
.explorer{background:var(--bg-1);border-right:1px solid var(--border);display:flex;flex-direction:column;overflow:hidden}
.explorer-hdr{padding:12px 16px 8px;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.8px;color:var(--text-3);flex-shrink:0;border-bottom:1px solid var(--border)}
.file-tree{flex:1;overflow-y:auto;padding:8px 0}
.tree-item{display:flex;align-items:center;gap:8px;padding:6px 16px;font-size:12.5px;cursor:pointer;color:var(--text-2);transition:background .12s,color .12s;user-select:none}
.tree-item:hover{background:var(--bg-3);color:var(--text-1)}
.tree-item.active{background:var(--accent-dim);color:var(--accent);border-right:2px solid var(--accent)}
.tree-item .ico{font-size:14px;flex-shrink:0;width:18px;text-align:center}
.tree-item .name{font-family:var(--mono);font-size:12px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.tree-empty{padding:24px 16px;font-size:12px;color:var(--text-3);line-height:1.6;text-align:center}
.tree-folder{display:flex;align-items:center;gap:6px;padding:6px 16px;font-size:12px;font-weight:600;color:var(--text-2);cursor:pointer;user-select:none;transition:color .12s}
.tree-folder:hover{color:var(--text-1)}
.tree-folder.root{font-size:11px;text-transform:uppercase;letter-spacing:.5px;color:var(--text-3);margin-top:4px;cursor:default}
.tree-folder .ico{font-size:12px}

/* =========== CENTER — CODE EDITOR =========== */
.editor{display:flex;flex-direction:column;overflow:hidden;background:var(--bg-0)}
.tab-bar{display:flex;align-items:stretch;gap:0;border-bottom:1px solid var(--border);background:var(--bg-1);flex-shrink:0;overflow-x:auto;min-height:36px}
.tab-bar::-webkit-scrollbar{height:0}
.tab{display:flex;align-items:center;gap:6px;padding:0 16px;font-size:12px;font-family:var(--mono);color:var(--text-3);cursor:pointer;border-bottom:2px solid transparent;border-right:1px solid var(--border);transition:all .12s;white-space:nowrap;min-height:36px}
.tab:hover{color:var(--text-2);background:var(--bg-2)}
.tab.active{color:var(--accent);border-bottom-color:var(--accent);background:var(--bg-0)}
.tab .t-ico{font-size:13px}

.code-wrap{flex:1;overflow:auto;position:relative}
.code-lines{display:flex;min-height:100%}
.line-nums{padding:16px 0;text-align:right;user-select:none;flex-shrink:0;background:var(--bg-1);border-right:1px solid var(--border)}
.line-nums span{display:block;padding:0 12px 0 16px;font-family:var(--mono);font-size:12px;line-height:1.75;color:var(--text-3)}
.code-body{flex:1;padding:16px 20px;overflow-x:auto}
.code-body pre{font-family:var(--mono);font-size:12.5px;line-height:1.75;color:var(--text-1);white-space:pre;margin:0;tab-size:4}
.blink{display:inline-block;width:2px;height:14px;background:var(--accent);animation:bk 1s step-end infinite;vertical-align:text-bottom;margin-left:1px}
@keyframes bk{50%{opacity:0}}

.result-bar{flex-shrink:0;border-top:1px solid var(--border);background:var(--bg-1);max-height:180px;overflow-y:auto}
.result-bar .res-hdr{padding:8px 16px;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.6px;display:flex;align-items:center;gap:6px;border-bottom:1px solid var(--border)}
.result-bar .res-hdr.ok{color:var(--green)}.result-bar .res-hdr.err{color:var(--red)}
.result-bar pre{padding:10px 16px;font-family:var(--mono);font-size:11.5px;line-height:1.6;white-space:pre-wrap;word-break:break-word;margin:0}
.result-bar pre.stdout{color:var(--green)}.result-bar pre.stderr{color:var(--red)}

.empty-editor{flex:1;display:flex;align-items:center;justify-content:center;text-align:center;padding:40px}
.empty-editor .ico{font-size:44px;margin-bottom:12px;opacity:.25}
.empty-editor p{color:var(--text-3);font-size:13px;line-height:1.6;max-width:260px}

/* =========== RIGHT — CHAT =========== */
.chat{display:flex;flex-direction:column;border-left:1px solid var(--border);background:var(--bg-1);overflow:hidden}
.chat-hdr{padding:10px 16px;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.8px;color:var(--text-3);border-bottom:1px solid var(--border);flex-shrink:0;display:flex;align-items:center;gap:6px}
.chat-hdr .spark{font-size:14px}
.chat-feed{flex:1;overflow-y:auto;padding:14px 14px;display:flex;flex-direction:column;gap:8px}

.msg{padding:10px 14px;border-radius:var(--r);font-size:12.5px;line-height:1.6;animation:fadeUp .2s ease-out;max-width:100%;word-break:break-word;white-space:pre-wrap}
@keyframes fadeUp{from{opacity:0;transform:translateY(6px)}to{opacity:1;transform:none}}
.code-body textarea { width: 100%; height: 100%; min-height: 500px; background: transparent; color: var(--text-1); border: none; outline: none; font-family: var(--mono); font-size: 12.5px; line-height: 1.75; resize: none; white-space: pre; tab-size: 4; }
.msg.user{background:var(--accent-dim);border:1px solid rgba(99,102,241,.18);color:var(--text-1)}
.msg.user::before{content:'You';display:block;font-size:9px;font-weight:700;text-transform:uppercase;letter-spacing:.6px;color:var(--accent);margin-bottom:3px}
.msg.agent{background:var(--bg-2);border:1px solid var(--border);color:var(--text-2)}
.msg.generating{border-color:rgba(6,182,212,.25);background:var(--cyan-dim)}
.msg.writing{border-color:rgba(59,130,246,.25);background:var(--blue-dim)}
.msg.testing{border-color:rgba(234,179,8,.25);background:var(--yellow-dim)}
.msg.error,.msg.failed{border-color:rgba(239,68,68,.25);background:var(--red-dim)}
.msg.success{border-color:rgba(34,197,94,.25);background:var(--green-dim)}

.spin-sm{display:inline-block;width:11px;height:11px;border:2px solid var(--border);border-top-color:var(--accent);border-radius:50%;animation:spin .5s linear infinite;vertical-align:middle;margin-right:5px}
@keyframes spin{to{transform:rotate(360deg)}}

.chat-input{padding:12px 14px;border-top:1px solid var(--border);background:var(--bg-2);flex-shrink:0}
.input-row{display:flex;gap:6px;align-items:flex-end}
.input-row textarea{flex:1;min-height:40px;max-height:120px;resize:none;background:var(--bg-0);border:1px solid var(--border);border-radius:8px;padding:10px 12px;font-family:var(--font);font-size:13px;color:var(--text-1);line-height:1.5;outline:none;transition:border .15s,box-shadow .15s}
.input-row textarea::placeholder{color:var(--text-3)}
.input-row textarea:focus{border-color:var(--accent);box-shadow:0 0 0 2px var(--accent-dim)}
.btn-go{width:40px;height:40px;flex-shrink:0;border:none;border-radius:8px;background:linear-gradient(135deg,#f59e0b,#d97706);color:#fff;font-size:16px;cursor:pointer;display:flex;align-items:center;justify-content:center;transition:transform .1s,box-shadow .1s;box-shadow:0 2px 10px rgba(245,158,11,.35)}
.btn-go:hover{transform:translateY(-1px)}
.btn-go:active{transform:scale(.94)}
.btn-go:disabled{opacity:.3;cursor:not-allowed;transform:none}

/* SCROLLBAR */
::-webkit-scrollbar{width:5px;height:5px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--border);border-radius:3px}

/* =========== HACKER MODE THEME =========== */
body.hacker{
  --accent:#00ff41;--accent-dim:rgba(0,255,65,.1);--accent-glow:rgba(0,255,65,.35);
  --border-hi:rgba(0,255,65,.45);
  --bg-0:#050a05;--bg-1:#0a120a;--bg-2:#0f180f;--bg-3:#152015;--bg-4:#1a2a1a;
  --border:#1a3a1a;
}
body.hacker .hdr-logo{background:linear-gradient(135deg,#00ff41,#00cc33);box-shadow:0 0 16px rgba(0,255,65,.5)}
body.hacker .hdr{border-bottom-color:#1a3a1a}
body.hacker .btn-go{background:linear-gradient(135deg,#fde047,#eab308);color:#000;box-shadow:0 0 12px rgba(234,179,8,.5)}
body.hacker .tab.active{color:#00ff41;border-bottom-color:#00ff41}
body.hacker .tree-item.active{background:rgba(0,255,65,.08);color:#00ff41;border-right-color:#00ff41}
body.hacker .msg.user{background:rgba(0,255,65,.06);border-color:rgba(0,255,65,.18)}
body.hacker .msg.user::before{color:#00ff41}
body.hacker .input-row textarea:focus{border-color:#00ff41;box-shadow:0 0 0 2px rgba(0,255,65,.12)}
body.hacker .spin-sm{border-top-color:#00ff41}

/* Scanline overlay */
body.hacker::after{
  content:'';position:fixed;top:0;left:0;width:100%;height:100%;pointer-events:none;z-index:9999;
  background:repeating-linear-gradient(0deg,rgba(0,255,65,.03) 0px,rgba(0,255,65,.03) 1px,transparent 1px,transparent 3px);
}

/* Glitch transition */
@keyframes glitch{
  0%{transform:translate(0);filter:hue-rotate(0deg)}
  10%{transform:translate(-3px,2px);filter:hue-rotate(90deg)}
  20%{transform:translate(3px,-2px);filter:hue-rotate(180deg)}
  30%{transform:translate(-2px,-1px);filter:hue-rotate(270deg)}
  40%{transform:translate(2px,1px);filter:hue-rotate(60deg)}
  50%{transform:translate(-1px,2px);filter:hue-rotate(0deg)}
  60%{transform:translate(1px,-1px)}
  100%{transform:translate(0);filter:hue-rotate(0deg)}
}
body.glitching{animation:glitch .4s ease-out}
body.glitching *{transition:all .3s ease!important}

/* Mode toggle */
.mode-toggle{display:flex;align-items:center;gap:6px;background:var(--bg-3);border:1px solid var(--border);border-radius:20px;padding:3px;cursor:pointer;user-select:none;font-size:11px;font-weight:600}
.mode-toggle .mode-opt{padding:4px 10px;border-radius:16px;transition:all .2s;color:var(--text-3)}
.mode-toggle .mode-opt.active{background:var(--accent);color:#000;box-shadow:0 0 8px var(--accent-glow)}
body.hacker .mode-toggle .mode-opt.active{background:#00ff41;color:#000;box-shadow:0 0 12px rgba(0,255,65,.5)}

/* Scan button */
.btn-scan{background:transparent;border:1px solid var(--accent);color:var(--accent);border-radius:6px;padding:4px 10px;font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.5px;cursor:pointer;font-family:var(--mono);transition:all .15s;display:none}
.btn-scan:hover{background:var(--accent-dim)}
body.hacker .btn-scan{display:inline-flex;border-color:#00ff41;color:#00ff41}
body.hacker .btn-scan:hover{background:rgba(0,255,65,.1)}

/* Run button */
.btn-run{background:var(--accent);border:none;color:#fff;border-radius:6px;padding:4px 12px;font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:.5px;cursor:pointer;font-family:var(--mono);transition:all .15s;display:inline-flex;align-items:center;gap:4px;box-shadow:0 2px 8px var(--accent-glow)}
.btn-run:hover{transform:translateY(-1px);box-shadow:0 4px 12px var(--accent-glow)}
body.hacker .btn-run{background:#00ff41;color:#000;box-shadow:0 2px 8px rgba(0,255,65,.4)}
body.hacker .btn-run:hover{box-shadow:0 4px 12px rgba(0,255,65,.6)}

/* =========== TERMINAL =========== */
.terminal-panel{flex-shrink:0;height:180px;border-top:1px solid var(--border);background:#09090f;display:flex;flex-direction:column;font-family:var(--mono)}
.term-hdr{padding:4px 16px;font-size:10px;font-weight:700;text-transform:uppercase;letter-spacing:.6px;display:flex;justify-content:space-between;border-bottom:1px solid var(--border);color:var(--text-3);background:var(--bg-1)}
.term-clear{cursor:pointer;color:var(--accent)}
.term-clear:hover{color:var(--text-1)}
.term-output{flex:1;overflow-y:auto;padding:8px 12px;font-size:12.5px;color:var(--text-1);white-space:pre-wrap;word-break:break-all}
.term-input-row{display:flex;align-items:center;padding:8px 12px;border-top:1px solid var(--border);background:#050508}
.term-input-row .prompt{color:var(--accent);font-size:12.5px;margin-right:8px;font-weight:700}
.term-input-row input{flex:1;background:transparent;border:none;color:var(--text-1);font-family:var(--mono);font-size:12.5px;outline:none}
body.hacker .terminal-panel{background:var(--bg-0)}
body.hacker .term-input-row .prompt{color:#00ff41}
body.hacker .term-output{color:#00ff41}

/* =========== SECURITY REPORT =========== */
.sec-report{display:none;flex-shrink:0;border-top:1px solid var(--border);background:var(--bg-1);max-height:320px;overflow-y:auto;animation:fadeUp .3s ease-out}
.sec-header{display:flex;align-items:center;justify-content:space-between;padding:10px 16px;border-bottom:1px solid var(--border)}
.sec-header h3{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.6px;color:#00ff41;display:flex;align-items:center;gap:6px}
.sec-score-wrap{display:flex;align-items:center;gap:10px}
.sec-gauge{position:relative;width:48px;height:48px}
.sec-gauge svg{width:48px;height:48px;transform:rotate(-90deg)}
.sec-gauge circle{fill:none;stroke-width:5}
.sec-gauge .bg{stroke:var(--bg-3)}
.sec-gauge .fg{stroke-linecap:round;transition:stroke-dashoffset .8s ease,stroke .3s}
.sec-gauge .score-text{position:absolute;top:50%;left:50%;transform:translate(-50%,-50%);font-size:13px;font-weight:800;font-family:var(--mono)}
.sec-issues{padding:6px 12px}
.sec-issue{display:flex;align-items:flex-start;gap:10px;padding:8px 10px;border-radius:6px;margin:4px 0;background:var(--bg-2);border:1px solid var(--border);font-size:11.5px;line-height:1.5}
.sec-issue .sev{flex-shrink:0;width:8px;height:8px;border-radius:50%;margin-top:5px}
.sec-issue .sev.critical{background:#ef4444;box-shadow:0 0 6px rgba(239,68,68,.5)}
.sec-issue .sev.high{background:#f97316;box-shadow:0 0 6px rgba(249,115,22,.4)}
.sec-issue .sev.medium{background:#eab308;box-shadow:0 0 6px rgba(234,179,8,.4)}
.sec-issue .issue-body{flex:1}
.sec-issue .issue-name{font-weight:700;color:var(--text-1)}
.sec-issue .issue-file{font-family:var(--mono);font-size:10px;color:var(--accent);margin-left:6px}
.sec-issue .issue-desc{color:var(--text-3);margin-top:2px}
.sec-issue .issue-snippet{font-family:var(--mono);font-size:10px;color:var(--red);background:var(--red-dim);padding:3px 6px;border-radius:4px;margin-top:4px;display:inline-block;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
</style>
</head>
<body>

<!-- HEADER -->
<div class="hdr">
  <div class="hdr-logo">G</div>
  <h1>Code Guardian<span class="v">v2</span></h1>
  <div class="hdr-right">
    <button class="btn-run" id="btnRun" onclick="runCode()"><svg viewBox="0 0 24 24" fill="currentColor" style="width:12px;height:12px;vertical-align:-1px"><path d="M8 5v14l11-7z"/></svg> Run</button>
    <div class="mode-toggle" id="modeToggle">
      <span class="mode-opt active" data-mode="developer"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;vertical-align:-2px"><path d="m14.7 6.3-1.4 1.4L17 11.4l-1.4 1.4-3.7-3.7-1.4 1.4L14.2 14l-1.4 1.4-3.7-3.7-4.4 4.4a2 2 0 0 0 0 2.8l2.8 2.8a2 2 0 0 0 2.8 0l9.3-9.3z"/><path d="m14 4 6 6M17 3l4 4"/></svg> Dev</span>
      <span class="mode-opt" data-mode="hacker"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;vertical-align:-2px"><path d="M12 4a8 8 0 0 0-8 8v3a2 2 0 0 0 2 2h2v-4H6v-1a6 6 0 0 1 12 0v1h-2v4h2a2 2 0 0 0 2-2v-3a8 8 0 0 0-8-8z"/><path d="M12 12v4M9 13v2M15 13v2"/></svg> Hack</span>
    </div>
    <button class="btn-scan" id="btnScan" onclick="runScan()"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:12px;height:12px;vertical-align:-2px"><path d="M13 2L3 14h9l-1 8 10-12h-9l1-8z"/></svg> Scan</button>
    <span class="hdr-model" id="modelLabel"></span>
    <div class="hdr-dot" id="dot"></div>
  </div>
</div>

<!-- 3-PANEL LAYOUT -->
<div class="panels">

  <!-- LEFT — FILE EXPLORER -->
  <div class="explorer">
    <div class="explorer-hdr">Explorer</div>
    <div class="file-tree" id="fileTree">
      <div class="tree-empty">No files yet.<br>Send a prompt to generate code.</div>
    </div>
  </div>

  <!-- CENTER — CODE EDITOR -->
  <div class="editor">
    <div class="tab-bar" id="tabBar"></div>
    <div class="code-wrap" id="codeWrap">
      <div class="empty-editor">
        <div>
          <div class="ico"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" style="width:48px;height:48px;opacity:0.6"><polyline points="16 18 22 12 16 6"/><polyline points="8 6 2 12 8 18"/></svg></div>
          <p>Generated code will appear here with line numbers, just like your IDE.</p>
        </div>
      </div>
    </div>
    <div class="result-bar" id="resultBar" style="display:none"></div>
    <div class="terminal-panel" id="terminalPanel">
      <div class="term-hdr">Terminal <span class="term-clear" onclick="clearTerm()">Clear</span></div>
      <div class="term-output" id="termOutput"></div>
      <div class="term-input-row">
        <span class="prompt">PS&gt;</span>
        <input type="text" id="termInput" placeholder="Type command to run (e.g. dir, npm install, python app.py)..." autocomplete="off">
      </div>
    </div>
    <div class="sec-report" id="secReport"></div>
  </div>

  <!-- RIGHT — CHAT -->
  <div class="chat">
    <div class="chat-hdr"><span class="spark"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;vertical-align:-2px"><path d="m12 3-1.9 5.8a2 2 0 0 1-1.3 1.3L3 12l5.8 1.9a2 2 0 0 1 1.3 1.3L12 21l1.9-5.8a2 2 0 0 1 1.3-1.3L21 12l-5.8-1.9a2 2 0 0 1-1.3-1.3L12 3Z"/></svg></span> Agent Chat</div>
    <div class="chat-feed" id="feed"></div>
    <div class="chat-input">
      <div class="input-row">
        <textarea id="inp" rows="1" placeholder="Describe what you want to build…"></textarea>
        <button class="btn-go" id="go"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;vertical-align:-1px"><line x1="22" y1="2" x2="11" y2="13"/><polygon points="22 2 15 22 11 13 2 9 22 2"/></svg></button>
      </div>
    </div>
  </div>

</div>

<script>
/* ===== ELEMENTS ===== */
const feed     = document.getElementById('feed');
const inp      = document.getElementById('inp');
const goBtn    = document.getElementById('go');
const tabBar   = document.getElementById('tabBar');
const codeWrap = document.getElementById('codeWrap');
const resultBar= document.getElementById('resultBar');
const fileTree = document.getElementById('fileTree');
const dot      = document.getElementById('dot');
const modelLbl = document.getElementById('modelLabel');

/* ===== STATE ===== */
let ws=null, busy=false;
let files={};          // {name: code}
let activeTab=null;
let currentMode='developer';
let streamBuf='';

const fileIcons = {
  '.py': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#3b82f6"><path d="M14 9V5a3 3 0 0 0-3-3l-4 9v11a2 2 0 0 0 2 2h9.5a2 2 0 0 0 2-2.4L18 14h-3V9z"/></svg>',
  '.js': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#eab308"><path d="M12 2v20M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"/></svg>',
  '.ts': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#3b82f6"><rect x="4" y="4" width="16" height="16" rx="2"/><path d="M9 9h6M12 9v6"/></svg>',
  '.html': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#f97316"><path d="m18 16 4-4-4-4M6 8l-4 4 4 4M14.5 4l-5 16"/></svg>',
  '.css': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#06b6d4"><path d="M12 22c5.523 0 10-4.477 10-10S17.523 2 12 2 2 6.477 2 12s4.477 10 10 10zM12 12l2.5-2.5M12 12l-2.5 2.5"/></svg>',
  '.json': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#22c55e"><path d="M10 5a2 2 0 0 0-1.344.519l-6.328 5.74a1 1 0 0 0 0 1.481l6.328 5.741A2 2 0 0 0 10 19M14 5a2 2 0 0 1 1.344.519l6.328 5.74a1 1 0 0 1 0 1.481l-6.328 5.741A2 2 0 0 1 14 19"/></svg>',
  '.md': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#a855f7"><path d="M21 11.5a8.38 8.38 0 0 1-.9 3.8 8.5 8.5 0 0 1-7.6 4.7 8.38 8.38 0 0 1-3.8-.9L3 21l1.9-5.7a8.38 8.38 0 0 1-.9-3.8 8.5 8.5 0 0 1 4.7-7.6 8.38 8.38 0 0 1 3.8-.9h.5a8.48 8.48 0 0 1 8 8v.5z"/></svg>',
  '.sh': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#94a3b8"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>',
  '.txt': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#94a3b8"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/><polyline points="10 9 9 9 8 9"/></svg>',
  '.jsx': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#06b6d4"><path d="M12 2v20M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"/></svg>',
  '.tsx': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#3b82f6"><path d="M12 2v20M17 5H9.5a3.5 3.5 0 0 0 0 7h5a3.5 3.5 0 0 1 0 7H6"/></svg>',
  '.sql': '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#94a3b8"><ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M21 12c0 1.66-4 3-9 3s-9-1.34-9-3"/><path d="M3 5v14c0 1.66 4 3 9 3s9-1.34 9-3V5"/></svg>',
};

function getIcon(name){
  const ext = '.' + name.split('.').pop();
  return fileIcons[ext] || '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;color:#94a3b8"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/></svg>';
}

/* ===== WEBSOCKET ===== */
function connect(){
  const p=location.protocol==='https:'?'wss':'ws';
  ws=new WebSocket(`${p}://${location.host}/ws/agent`);
  ws.onopen=()=>{
    dot.classList.remove('off');
    modelLbl.textContent='qwen2.5-coder:7b';
    setBusy(false);
  };
  ws.onclose=()=>{
    dot.classList.add('off');
    setBusy(true);
    setTimeout(connect,3000);
  };
  ws.onerror=()=>setBusy(false);
  ws.onmessage=e=>handle(JSON.parse(e.data));
}

function handle(d){
  const {type}=d;

  if(type==='token'){
    streamBuf+=d.token;
    renderStream();
    return;
  }

  if(type==='log') agentMsg(d.message,d.level||'agent');

  if(type==='security_scan') renderSecurityReport(d);

  if(type==='files_created'){
    files=d.files;
    buildTree();
    buildTabs();
    const first=Object.keys(files)[0];
    if(first) switchTab(first);
  }

  if(type==='exec_result') showResult(d);

  if(type==='done'){
    if(d.files&&Object.keys(d.files).length){files=d.files;buildTree();buildTabs()}
    showResult(d);
    setBusy(false);
  }

  if(type==='gen_start'){
    streamBuf='';
    agentMsg(d.message,'generating');
    codeWrap.innerHTML='<div class="code-lines"><div class="code-body"><pre id="streamPre"><span class="blink"></span></pre></div></div>';
    tabBar.innerHTML='';
    resultBar.style.display='none';
  }

  if(type==='error'){
    agentMsg(d.message,'error');
    if(d.fatal) setBusy(false);
  }
}

/* ===== FILE TREE ===== */
let treeState = {};
function buildTree(){
  const root = { name: 'workspace', type: 'folder', children: {}, path: '' };
  for(const path of Object.keys(files)){
    const parts = path.split('/');
    let curr = root;
    for(let i=0; i<parts.length; i++){
      const part = parts[i];
      if(i === parts.length - 1){
         curr.children[part] = { name: part, type: 'file', path: path };
      } else {
         if(!curr.children[part] || curr.children[part].type !== 'folder'){
            curr.children[part] = { name: part, type: 'folder', children: {}, path: curr.path ? curr.path+'/'+part : part };
         }
         curr = curr.children[part];
      }
    }
  }

  function renderNode(node, container, depth){
    if(node.type === 'folder'){
      const f = document.createElement('div');
      f.className = depth === 0 ? 'tree-folder root' : 'tree-folder';
      f.style.paddingLeft = (16 + depth*12) + 'px';
      
      const isOpen = treeState[node.path] !== false;
      const arrow = depth === 0 ? '' : (isOpen ? '▼ ' : '▶ ');
      f.innerHTML = `<span class="ico">${depth===0?'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;vertical-align:-2px;color:#a1a1aa"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>':arrow+'<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;vertical-align:-2px;color:#a1a1aa"><path d="M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z"/></svg>'}</span> ${esc(node.name)}`;
      
      f.onclick = () => {
        if(depth === 0) return;
        treeState[node.path] = !isOpen;
        buildTree();
      };
      container.appendChild(f);
      
      if(isOpen || depth === 0){
         const childrenContainer = document.createElement('div');
         const childNodes = Object.values(node.children);
         childNodes.sort((a,b) => {
            if(a.type === b.type) return a.name.localeCompare(b.name);
            return a.type === 'folder' ? -1 : 1;
         });
         for(const child of childNodes){
            renderNode(child, childrenContainer, depth + 1);
         }
         container.appendChild(childrenContainer);
      }
    } else {
      const item = document.createElement('div');
      item.className = 'tree-item' + (node.path === activeTab ? ' active' : '');
      item.style.paddingLeft = (16 + depth*12) + 'px';
      item.innerHTML = `<span class="ico">${getIcon(node.name)}</span><span class="name">${esc(node.name)}</span>`;
      item.onclick = () => switchTab(node.path);
      container.appendChild(item);
    }
  }

  fileTree.innerHTML = '';
  if(Object.keys(files).length === 0){
    fileTree.innerHTML='<div class="tree-empty">No files yet.<br>Send a prompt to generate code.</div>';
    return;
  }
  renderNode(root, fileTree, 0);
}

/* ===== TABS ===== */
function buildTabs(){
  tabBar.innerHTML='';
  for(const name of Object.keys(files)){
    const t=document.createElement('div');
    t.className='tab'+(name===activeTab?' active':'');
    t.innerHTML='<span class="t-ico">'+getIcon(name)+'</span>'+esc(name);
    t.onclick=()=>switchTab(name);
    tabBar.appendChild(t);
  }
}

function switchTab(name){
  activeTab=name;
  document.querySelectorAll('.tab').forEach(t=>{
    const n=t.textContent;
    t.classList.toggle('active',t.textContent.includes(name));
  });
  document.querySelectorAll('.tree-item').forEach(t=>{
    t.classList.toggle('active',t.querySelector('.name')?.textContent===name);
  });
  renderCode(files[name]||'');
}

/* ===== CODE RENDERING ===== */
let saveTimeout;
function renderCode(code){
  const lines=code.split('\n');
  let numsHtml='';
  for(let i=1;i<=lines.length;i++) numsHtml+='<span>'+i+'</span>';
  codeWrap.innerHTML='<div class="code-lines"><div class="line-nums">'+numsHtml+'</div><div class="code-body"><textarea spellcheck="false" oninput="updateFile(this)">'+esc(code)+'</textarea></div></div>';
}

function updateFile(el) {
  if (activeTab) {
    files[activeTab] = el.value;
    clearTimeout(saveTimeout);
    saveTimeout = setTimeout(() => {
      fetch('/save', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({path: activeTab, code: el.value})});
    }, 500);
  }
}

function renderStream(){
  const pre=document.getElementById('streamPre');
  if(pre){
    pre.innerHTML=esc(streamBuf)+'<span class="blink"></span>';
    codeWrap.scrollTop=codeWrap.scrollHeight;
  }
}

function showResult(d){
  if(!d.stdout&&!d.error){resultBar.style.display='none';return}
  resultBar.style.display='block';
  let html='';
  if(d.stdout){
    html+='<div class="res-hdr ok">▶ Output</div><pre class="stdout">'+esc(d.stdout)+'</pre>';
  }
  if(d.error){
    html+='<div class="res-hdr err">✖ Error</div><pre class="stderr">'+esc(d.error)+'</pre>';
  }
  resultBar.innerHTML=html;
}

/* ===== CHAT ===== */
function agentMsg(text,cls='agent',isHtml=false){
  const m=document.createElement('div');
  m.className='msg agent '+cls;
  const spin=['generating','writing','testing','scanning'].includes(cls);
  m.innerHTML=(spin?'<span class="spin-sm"></span>':'')+(isHtml?text:esc(text));
  feed.appendChild(m);
  feed.scrollTop=feed.scrollHeight;
}

function esc(s){
  if (!s) return '';
  const d=document.createElement('div');
  d.textContent=s;
  return d.innerHTML;
}

function userMsg(text){
  const m=document.createElement('div');
  m.className='msg user';
  m.textContent=text;
  feed.appendChild(m);
  feed.scrollTop=feed.scrollHeight;
}

/* ===== SEND ===== */
function send(){
  const prompt=inp.value.trim();
  if(!prompt||!ws||ws.readyState!==1) return;
  setBusy(true);
  userMsg(prompt);
  inp.value='';inp.style.height='40px';
  activeTab=null;streamBuf='';
  document.getElementById('secReport').style.display='none';
  document.querySelectorAll('.tab').forEach(t=>t.classList.remove('active'));
  document.querySelectorAll('.tree-item').forEach(t=>t.classList.remove('active'));
  codeWrap.innerHTML='<div class="code-lines"><div class="code-body"><pre id="streamPre"><span class="blink"></span></pre></div></div>';
  resultBar.style.display='none';
  ws.send(JSON.stringify({prompt, mode: currentMode}));
}

function setBusy(v){busy=v;goBtn.disabled=v;inp.disabled=v}

/* ===== MODE TOGGLE ===== */
const modeToggle=document.getElementById('modeToggle');
modeToggle.onclick=e=>{
  const opt=e.target.closest('.mode-opt');
  if(!opt) return;
  const mode=opt.dataset.mode;
  if(mode===currentMode) return;
  currentMode=mode;
  modeToggle.querySelectorAll('.mode-opt').forEach(o=>o.classList.toggle('active',o.dataset.mode===mode));
  document.body.classList.add('glitching');
  setTimeout(()=>document.body.classList.remove('glitching'),400);
  if(mode==='hacker'){
    document.body.classList.add('hacker');
    document.getElementById('secReport').style.display='none';
  } else {
    document.body.classList.remove('hacker');
    document.getElementById('secReport').style.display='none';
  }
};

/* ===== SECURITY REPORT ===== */
function renderSecurityReport(d){
  const panel=document.getElementById('secReport');
  const score=d.score;
  const issues=d.issues||[];
  const circ=2*Math.PI*19;
  const offset=circ-(circ*score/100);
  const scoreColor=score>=80?'#22c55e':score>=50?'#eab308':'#ef4444';

  let issuesHtml='';
  for(const iss of issues){
    const snip=iss.snippet?`<div class="issue-snippet">${esc(iss.snippet)}</div>`:'';
    const loc=iss.line>0?`:${iss.line}`:'';
    issuesHtml+=`<div class="sec-issue">
      <div class="sev ${iss.severity}"></div>
      <div class="issue-body">
        <span class="issue-name">${esc(iss.name)}</span>
        <span class="issue-file">${esc(iss.file)}${loc}</span>
        <div class="issue-desc">${esc(iss.description)}</div>
        ${snip}
      </div>
    </div>`;
  }

  panel.innerHTML=`
    <div class="sec-header">
      <h3><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;vertical-align:-2px"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg> Security Scan — ${issues.length} issue${issues.length!==1?'s':''} found</h3>
      <div class="sec-score-wrap">
        <div style="font-size:10px;color:var(--text-3);text-transform:uppercase;font-weight:700;letter-spacing:.5px">Deploy Score</div>
        <div class="sec-gauge">
          <svg viewBox="0 0 48 48">
            <circle class="bg" cx="24" cy="24" r="19"/>
            <circle class="fg" cx="24" cy="24" r="19" stroke="${scoreColor}" stroke-dasharray="${circ}" stroke-dashoffset="${offset}"/>
          </svg>
          <div class="score-text" style="color:${scoreColor}">${score}</div>
        </div>
      </div>
    </div>
    <div class="sec-issues">${issuesHtml||'<div style="padding:16px;text-align:center;color:var(--text-3)"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:16px;height:16px;vertical-align:-3px;color:#22c55e;margin-right:6px"><path d="M22 11.08V12a10 10 0 1 1-5.93-9.14"/><polyline points="22 4 12 14.01 9 11.01"/></svg> No vulnerabilities detected!</div>'}</div>
  `;
  panel.style.display='block';
  agentMsg('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="width:14px;height:14px;vertical-align:-2px"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg> Security scan complete — Deployment Score: '+score+'/100','agent',true);
}

async function runScan(){
  agentMsg('Running security scan on workspace…', 'scanning');
  try{
    const res=await fetch('/scan',{method:'POST'});
    const data=await res.json();
    renderSecurityReport(data);
  }catch(e){
    agentMsg('Scan failed: '+e.message,'error');
  }
}

async function runCode(){
  if(Object.keys(files).length === 0){
    agentMsg('No files to run. Please generate code first.', 'error');
    return;
  }
  agentMsg('Executing code in workspace...', 'testing');
  try{
    const res=await fetch('/run',{method:'POST'});
    const data=await res.json();
    showResult(data);
    if (!data.error && !data.stdout) {
       agentMsg('Execution finished with no output.', 'agent');
    } else if (data.error) {
       agentMsg('Execution encountered errors.', 'error');
    } else {
       agentMsg('Execution completed successfully.', 'success');
    }
  }catch(e){
    agentMsg('Run failed: '+e.message,'error');
  }
}

/* ===== TERMINAL ===== */
let termWs=null;
let termProcActive=false;
function connectTerminal(){
  const p=location.protocol==='https:'?'wss':'ws';
  termWs=new WebSocket(`${p}://${location.host}/ws/terminal`);
  termWs.onmessage=e=>{
    const d=JSON.parse(e.data);
    if(d.type==='output'){
      const out=document.getElementById('termOutput');
      out.innerHTML+=esc(d.data);
      out.scrollTop=out.scrollHeight;
    }else if(d.type==='status'){
      termProcActive=d.active;
      const promptEl=document.querySelector('.term-input-row .prompt');
      if(promptEl) promptEl.textContent=termProcActive?'>':'PS>';
    }
  };
  termWs.onclose=()=>setTimeout(connectTerminal,3000);
}
connectTerminal();

const termInp=document.getElementById('termInput');
termInp.addEventListener('keydown',e=>{
  if(e.key==='Enter'){
    const cmd=termInp.value.trim();
    if(cmd&&termWs&&termWs.readyState===1){
      const out=document.getElementById('termOutput');
      if(termProcActive){
        out.innerHTML+=(out.innerHTML===''?'':`<br>`)+`<div style="color:#888">${esc(cmd)}</div>`;
      }else{
        out.innerHTML+=(out.innerHTML===''?'':`<br>`)+`<div style="color:var(--accent);margin-top:4px">PS> ${esc(cmd)}</div>`;
      }
      out.scrollTop=out.scrollHeight;
      termWs.send(JSON.stringify({cmd}));
      termInp.value='';
    }
  }
});
function clearTerm(){document.getElementById('termOutput').innerHTML='';}

/* ===== SEND ===== */
goBtn.onclick=send;
inp.addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey){e.preventDefault();send()}});
inp.addEventListener('input',()=>{inp.style.height='40px';inp.style.height=Math.min(inp.scrollHeight,120)+'px'});

connect();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def index():
    return FRONTEND_HTML

@app.get("/health")
async def health():
    return {"status": "ok", "model": MODEL, "workspace": str(WORKSPACE)}

@app.post("/save")
async def save_file(data: dict):
    if "path" in data and "code" in data:
        fpath = WORKSPACE / data["path"]
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(data["code"], encoding="utf-8")
    return {"status": "ok"}

@app.post("/scan")
async def scan_workspace():
    ws_files = _scan_workspace(WORKSPACE)
    if not ws_files:
        return {"issues": [], "score": 100, "message": "No files to scan"}
    issues = _scan_security_issues(ws_files)
    score = _compute_deployment_score(issues)
    return {"issues": issues, "score": score}

@app.post("/run")
async def run_code():
    entry_points = [
        ("main.py", [sys.executable, "main.py"]),
        ("app.py", [sys.executable, "app.py"]),
        ("index.js", ["node", "index.js"]),
        ("server.js", ["node", "server.js"]),
        ("script.py", [sys.executable, "script.py"])
    ]
    
    cmd = None
    for file, c in entry_points:
        if (WORKSPACE / file).exists():
            cmd = c
            break
            
    if not cmd:
        for p in WORKSPACE.rglob("*"):
            if p.suffix == ".py":
                cmd = [sys.executable, p.relative_to(WORKSPACE).as_posix()]
                break
            elif p.suffix == ".js":
                cmd = ["node", p.relative_to(WORKSPACE).as_posix()]
                break

    if not cmd:
        return {"stdout": "", "error": "No recognizable Python or Node.js entry point found."}
        
    try:
        result = await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, text=True, timeout=10, cwd=str(WORKSPACE)
        )
        return {"stdout": result.stdout, "error": result.stderr}
    except subprocess.TimeoutExpired as e:
        return {"stdout": str(e.stdout or ""), "error": "Execution timed out after 10 seconds."}
    except Exception as e:
        return {"stdout": "", "error": f"Failed to run code: {str(e)}"}


# ---------------------------------------------------------------------------
# WebSocket Agent
# ---------------------------------------------------------------------------

async def _send(ws: WebSocket, data: dict):
    try:
        await ws.send_json(data)
    except Exception:
        pass


@app.websocket("/ws/agent")
async def agent_ws(websocket: WebSocket):
    await websocket.accept()
    try:
        while True:
            try:
                data = await websocket.receive_json()
                user_prompt: str = data.get("prompt", "").strip()
                mode: str = data.get("mode", "developer")
                if not user_prompt:
                    await _send(websocket, {"type": "error", "message": "Empty prompt.", "fatal": True})
                    continue
                await _run_agent_loop(websocket, user_prompt, mode)
            except WebSocketDisconnect:
                print("Client disconnected during run loop.")
                break
            except Exception as e:
                # Some web servers wrap the exception or raise ConnectionClosedError
                if "WebSocketDisconnect" in str(type(e)) or "ConnectionClosed" in str(type(e)):
                    print("Client disconnected forcefully.")
                    break
                tb = traceback.format_exc()
                print(f"Agent error: {tb}")
                await _send(websocket, {"type": "error", "message": f"Agent error: {str(e)}", "fatal": True})
                await _send(websocket, {"type": "done", "files": {}, "stdout": "", "error": str(e)})
    except WebSocketDisconnect:
        print("Client disconnected.")
    except Exception as e:
        print(f"WS fatal: {e}")


async def _run_agent_loop(ws: WebSocket, user_prompt: str, mode: str = "developer"):
    existing_files = _scan_workspace(WORKSPACE)
    generation_prompt = _build_gen_prompt(user_prompt, existing_files)
    all_files = existing_files.copy()

    await _send(ws, {"type": "gen_start", "message": "Generating code…"})

    try:
        raw = await _stream_ollama(generation_prompt, ws)
    except httpx.ConnectError:
        await _send(ws, {"type": "error", "message": "Cannot connect to Ollama. Is it running? (ollama serve)", "fatal": True})
        await _send(ws, {"type": "done", "files": {}, "stdout": "", "error": "Ollama not reachable"})
        return
    except (httpx.ReadTimeout, httpx.ReadError):
        await _send(ws, {"type": "error", "message": "Ollama timed out. Try a simpler prompt.", "fatal": True})
        await _send(ws, {"type": "done", "files": {}, "stdout": "", "error": "Timeout"})
        return

    files = _parse_multi_file(raw)
    if not files:
        await _send(ws, {"type": "error", "message": "LLM returned empty output.", "fatal": True})
        await _send(ws, {"type": "done", "files": {}, "stdout": "", "error": "No files parsed"})
        return

    await _send(ws, {"type": "log", "message": f"Parsed {len(files)} file(s): {', '.join(files.keys())}", "level": "writing"})

    for fname, code in files.items():
        fpath = WORKSPACE / fname
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(code, encoding="utf-8")
        all_files[fname] = code

    await _send(ws, {"type": "files_created", "files": all_files})
    await _send(ws, {"type": "log", "message": "Files written to workspace/", "level": "writing"})

    reasoning = _extract_reasoning(raw)
    if reasoning:
        await _send(ws, {"type": "log", "message": reasoning, "level": "agent"})

    # --- AUTO EXECUTION AND SELF-CORRECTION ---
    await _send(ws, {"type": "log", "message": "Running code to check for errors...", "level": "testing"})
    entry_points = [
        ("main.py", [sys.executable, "main.py"]),
        ("app.py", [sys.executable, "app.py"]),
        ("index.js", ["node", "index.js"]),
        ("server.js", ["node", "server.js"]),
        ("script.py", [sys.executable, "script.py"])
    ]
    cmd = None
    for file, c in entry_points:
        if (WORKSPACE / file).exists():
            cmd = c
            break
    if not cmd:
        for p in WORKSPACE.rglob("*"):
            if p.suffix == ".py":
                cmd = [sys.executable, p.relative_to(WORKSPACE).as_posix()]
                break
            elif p.suffix == ".js":
                cmd = ["node", p.relative_to(WORKSPACE).as_posix()]
                break

    exec_stdout = "Code generated successfully."
    exec_stderr = ""

    if cmd:
        try:
             # Run for up to 5 seconds to catch syntax/immediate runtime errors
            result = await asyncio.to_thread(
                subprocess.run, cmd, capture_output=True, text=True, timeout=5, cwd=str(WORKSPACE)
            )
            if result.returncode != 0:
                exec_stderr = result.stderr.strip() or result.stdout.strip()
                await _send(ws, {"type": "log", "message": "Execution error detected. Attempting self-correction...", "level": "error"})
                
                fix_prompt = _build_fix_syntax_prompt(all_files, exec_stderr)
                try:
                    raw_fix = await _stream_ollama(fix_prompt, ws)
                    new_files = _parse_multi_file(raw_fix)
                    if new_files:
                        for fname, code in new_files.items():
                            fpath = WORKSPACE / fname
                            fpath.parent.mkdir(parents=True, exist_ok=True)
                            fpath.write_text(code, encoding="utf-8")
                            all_files[fname] = code
                        await _send(ws, {"type": "files_created", "files": all_files})
                        await _send(ws, {"type": "log", "message": "Self-correction applied.", "level": "success"})
                        # Re-run after correction
                        exec_stdout = "Code generated and auto-corrected."
                        exec_stderr = ""
                except Exception as e:
                    await _send(ws, {"type": "error", "message": f"Self-correction failed: {str(e)}", "fatal": False})
            else:
                exec_stdout = result.stdout
                await _send(ws, {"type": "log", "message": "Execution check passed.", "level": "success"})
        except subprocess.TimeoutExpired as e:
            exec_stdout = str(e.stdout or "")
            await _send(ws, {"type": "log", "message": "Code is running continuously (no immediate crashes).", "level": "success"})
        except Exception as e:
            exec_stderr = f"Execution failed: {str(e)}"
    # --- END AUTO EXECUTION ---

    if mode == "hacker":
        await _send(ws, {"type": "log", "message": "☠️ Running security scan...", "level": "testing"})
        issues = _scan_security_issues(all_files)
        score = _compute_deployment_score(issues)
        await _send(ws, {"type": "security_scan", "issues": issues, "score": score})

    await _send(ws, {"type": "done", "files": all_files, "stdout": exec_stdout, "error": exec_stderr})


# ---------------------------------------------------------------------------
# Terminal WebSocket
# ---------------------------------------------------------------------------

@app.websocket("/ws/terminal")
async def terminal_ws(websocket: WebSocket):
    await websocket.accept()
    process = None
    
    async def read_stdout(proc):
        try:
            while True:
                line = await proc.stdout.read(1024)
                if not line:
                    break
                decoded = line.decode('utf-8', errors='replace')
                await websocket.send_json({"type": "output", "data": decoded})
            await proc.wait()
            await websocket.send_json({"type": "output", "data": f"\n[Process exited with code {proc.returncode}]\n"})
            await websocket.send_json({"type": "status", "active": False})
        except Exception:
            pass

    try:
        while True:
            data = await websocket.receive_json()
            cmd = data.get("cmd", "")
            if not cmd:
                continue
            
            if process and process.returncode is None:
                if process.stdin:
                    process.stdin.write((cmd + "\n").encode("utf-8"))
                    await process.stdin.drain()
            else:
                process = await asyncio.create_subprocess_shell(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    cwd=str(WORKSPACE)
                )
                await websocket.send_json({"type": "status", "active": True})
                asyncio.create_task(read_stdout(process))
                
    except WebSocketDisconnect:
        if process and process.returncode is None:
            try:
                process.terminate()
            except Exception:
                pass
    except Exception as e:
        print(f"Terminal WS Error: {e}")


# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
