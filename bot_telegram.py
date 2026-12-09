# -*- coding: utf-8 -*-
"""Plataforma Cultural & Dantas Wats — Bot Telegram + Groq para Render."""
from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import requests
from openai import OpenAI

def _env_int(name: str, default: int, *, minimum: int, maximum: int | None = None) -> int:
    """Lê inteiro do ambiente com validação e fallback seguro."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logging.getLogger("bot").warning("%s inválida; usando valor padrão %s", name, default)
        return default
    if value < minimum or (maximum is not None and value > maximum):
        logging.getLogger("bot").warning("%s fora do intervalo permitido; usando %s", name, default)
        return default
    return value


_LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper()
if _LOG_LEVEL not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
    _LOG_LEVEL = "INFO"

logging.basicConfig(
    level=_LOG_LEVEL,
    format="%(asctime)s %(levelname)s [%(threadName)s] %(name)s: %(message)s",
)
log = logging.getLogger("bot")

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---- Configuração centralizada; segredos vêm exclusivamente do ambiente ----
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
ADMIN_TELEGRAM_ID = os.getenv("ADMIN_TELEGRAM_ID", "5672036643").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip() or "openai/gpt-oss-120b"
PORT = _env_int("PORT", 10000, minimum=1, maximum=65535)
MAX_WORKERS = _env_int("BOT_WORKERS", 4, minimum=1, maximum=32)

_default_data_dir = "/data/plataforma_cultural" if os.getenv("RENDER") else "./plataforma_cultural"
BASE_DIR = Path(os.getenv("PLATAFORMA_DIR", _default_data_dir)).expanduser()
BASE_DIR.mkdir(parents=True, exist_ok=True)
DATA_FILE = BASE_DIR / "data.json"
AUDIT_FILE = BASE_DIR / "audit.jsonl"
APP_CONFIG = {
    "brand_name": "Plataforma Cultural & Dantas Wats",
    "tagline": "Inteligência operacional para cultura e automação elétrica em Salvador.",
    "max_message_chars": 5000,
    "min_seconds_between_ai_calls": 3,
    "privacy_notice": "Protótipo. Não envie dados bancários ou sigilosos.",
    "plans": {
        "gratuito": {"label": "Explorador", "limits": {"projects": 1, "landingpages_month": 0}},
        "essencial": {"label": "Essencial", "limits": {"projects": 3, "landingpages_month": 2}},
        "profissional": {"label": "Profissional", "limits": {"projects": 10, "landingpages_month": 10}},
        "institucional": {"label": "Coletivos e Instituições", "limits": {"projects": 30, "landingpages_month": 30}},
    },
}
SYSTEM_PROMPT = (
    "Você é o assistente técnico, comercial e estratégico da Plataforma Cultural & Dantas Wats, "
    "em Salvador/BA. Atua em duas frentes: (1) captação e assessoria cultural (capoeira, shows, "
    "rider técnico e projetos para editais); (2) serviços elétricos e automação (painéis de comando, "
    "soft starters e NBR 5410). Responda em português, de forma clara, objetiva e prática. "
    "Não invente normas, valores ou prazos; quando faltar informação, diga o que precisa ser confirmado."
)
QUESTIONS = [
    ("nome", "Como se chama o projeto?"),
    ("area", "Qual é a linguagem/área? Ex.: capoeira, música, dança, elétrica, automação."),
    ("territorio", "Em qual município e estado acontecerá?"),
    ("resumo", "Descreva a ideia principal em poucas frases."),
    ("publico", "Quem será beneficiado e qual o público estimado?"),
    ("objetivos", "Quais resultados deseja alcançar?"),
    ("atividades", "Quais atividades serão realizadas?"),
    ("duracao", "Qual será a duração ou o período previsto?"),
    ("orcamento", "Qual o orçamento estimado e principais despesas?"),
    ("acessibilidade", "Que medidas de inclusão ou conformidade técnica serão adotadas?"),
]

HTTP = requests.Session()
HTTP.headers.update({"User-Agent": "PlataformaCulturalBot/1.0"})
TELEGRAM_API = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}" if TELEGRAM_BOT_TOKEN else ""
client_groq = (
    OpenAI(
        base_url="https://api.groq.com/openai/v1",
        api_key=GROQ_API_KEY,
        timeout=45.0,
        max_retries=2,
    )
    if GROQ_API_KEY
    else None
)

DB_LOCK = threading.RLock()
USER_LOCKS_LOCK = threading.Lock()
USER_LOCKS: dict[str, threading.Lock] = {}
AI_CALLS_LOCK = threading.Lock()
LAST_AI_CALL: dict[str, float] = {}
STOP = threading.Event()

# Operational heartbeat for the Telegram long-polling loop. Liveness remains
# separate from readiness so an independent monitor can detect a disconnected bot.
POLL_STALE_AFTER_SECONDS = 90
POLL_HEALTH_LOCK = threading.Lock()
POLL_HEALTH = {
    "state": "starting",
    "bot_authenticated": False,
    "last_successful_poll_at": None,
    "last_successful_poll_epoch": None,
    "last_error_code": None,
}


def record_poll_health(
    state: str,
    *,
    authenticated: bool | None = None,
    error_code: int | None = None,
    successful_poll: bool = False,
) -> None:
    """Update operational metadata only; never include credentials or user content."""
    with POLL_HEALTH_LOCK:
        POLL_HEALTH["state"] = state
        if authenticated is not None:
            POLL_HEALTH["bot_authenticated"] = authenticated
        POLL_HEALTH["last_error_code"] = error_code
        if successful_poll:
            now = time.time()
            POLL_HEALTH["last_successful_poll_epoch"] = now
            POLL_HEALTH["last_successful_poll_at"] = datetime.fromtimestamp(
                now, timezone.utc
            ).isoformat()


def polling_health_snapshot(now_epoch: float | None = None) -> tuple[int, dict]:
    """Return readiness based on recent successful Telegram getUpdates calls."""
    with POLL_HEALTH_LOCK:
        snapshot = dict(POLL_HEALTH)

    now = time.time() if now_epoch is None else now_epoch
    last_poll = snapshot.get("last_successful_poll_epoch")
    age_seconds = max(0, int(now - last_poll)) if isinstance(last_poll, (int, float)) else None

    reason = None
    if not TELEGRAM_BOT_TOKEN:
        reason = "bot_token_not_configured"
    elif not snapshot["bot_authenticated"]:
        reason = "telegram_not_authenticated"
    elif snapshot["state"] != "polling":
        reason = snapshot["state"]
    elif age_seconds is None:
        reason = "no_successful_poll_yet"
    elif age_seconds > POLL_STALE_AFTER_SECONDS:
        reason = "polling_heartbeat_stale"

    ready = reason is None
    return (200 if ready else 503), {
        "status": "ready" if ready else "not_ready",
        "telegram_polling": {
            "state": snapshot["state"],
            "bot_authenticated": snapshot["bot_authenticated"],
            "last_successful_poll_at": snapshot["last_successful_poll_at"],
            "last_successful_poll_age_seconds": age_seconds,
            "last_error_code": snapshot["last_error_code"],
            "reason": reason,
        },
    }


def load_json(path: Path, default):
    try:
        if path.exists():
            with path.open("r", encoding="utf-8") as f:
                return json.load(f)
    except (json.JSONDecodeError, OSError) as exc:
        log.exception("Não foi possível ler %s: %s", path, exc)
    return deepcopy(default)


DB = load_json(DATA_FILE, {"users": {}, "referrals": {}})
if not isinstance(DB, dict):
    DB = {"users": {}, "referrals": {}}
DB.setdefault("users", {})
DB.setdefault("referrals", {})
DB.setdefault("processed_updates", {})
UPDATE_CONTEXT = threading.local()


def save_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def save_db() -> None:
    if getattr(UPDATE_CONTEXT, "defer_save", False):
        return
    with DB_LOCK:
        save_json(DATA_FILE, DB)


def audit(event: str, actor_id=None, details=None) -> None:
    item = {"at": utc_now(), "event": event,
            "actor_id": str(actor_id) if actor_id is not None else None,
            "details": details or {}}
    try:
        with DB_LOCK:
            with AUDIT_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
    except OSError:
        log.exception("Falha ao gravar auditoria")


def get_user(uid) -> dict:
    key = str(uid)
    with DB_LOCK:
        if key not in DB["users"]:
            ref = secrets.token_urlsafe(6)
            DB["users"][key] = {
                "telegram_user_id": key,
                "plan": "institucional" if key == ADMIN_TELEGRAM_ID else "gratuito",
                "created_at": utc_now(), "state": None, "project": {},
                "projects": [], "referral_code": ref, "consent_notice_seen": False,
            }
            DB["referrals"][ref] = {"owner_id": key, "signups": 0}
            save_db()
            audit("user_created", key)
        user = DB["users"][key]
        # Compatibilidade com registros antigos.
        user.setdefault("plan", "gratuito")
        user.setdefault("state", None)
        user.setdefault("project", {})
        user.setdefault("projects", [])
        user.setdefault("consent_notice_seen", False)
        return user


def user_lock(uid) -> threading.Lock:
    key = str(uid)
    with USER_LOCKS_LOCK:
        if key not in USER_LOCKS:
            USER_LOCKS[key] = threading.Lock()
        return USER_LOCKS[key]


# ---- Servidor HTTP mínimo para health checks da hospedagem ----
class HealthCheckHandler(BaseHTTPRequestHandler):
    """Responde somente às rotas de saúde usadas pela plataforma."""

    server_version = "PlataformaHealth/1.0"

    def do_GET(self):
        route = urlsplit(self.path).path
        if route == "/readyz":
            status_code, payload = polling_health_snapshot()
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return

        if route not in ("/", "/health", "/healthz"):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        body = b"Plataforma Cultural & Dantas Wats: online\n"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        # Evita logs HTTP repetitivos; eventos da aplicação são registrados pelo logger.
        log.debug("HTTP health check: " + fmt, *args)


def run_http_server() -> None:
    """Executa o servidor de saúde; o contexto garante fechamento do socket."""
    with ThreadingHTTPServer(("0.0.0.0", PORT), HealthCheckHandler) as server:
        server.daemon_threads = True
        log.info("Health check HTTP escutando na porta %s", PORT)
        try:
            server.serve_forever(poll_interval=0.5)
        except OSError:
            log.exception("Servidor HTTP de saúde encerrou com erro")
            raise

# ---- Telegram helpers ----
def tg(method: str, request_timeout=30, **payload) -> dict:
    if not TELEGRAM_API:
        return {"ok": False, "error_code": 0, "description": "TELEGRAM_BOT_TOKEN não configurado"}
    try:
        response = HTTP.post(f"{TELEGRAM_API}/{method}", json=payload, timeout=request_timeout)
        try:
            result = response.json()
        except ValueError:
            return {"ok": False, "error_code": response.status_code, "description": response.text[:200]}
        if response.status_code >= 400 and result.get("ok"):
            return {"ok": False, "error_code": response.status_code, "description": "Erro HTTP do Telegram"}
        return result
    except requests.RequestException as exc:
        log.warning("Falha de comunicação com a API do Telegram (%s): %s", method, exc)
        return {"ok": False, "error_code": 0, "description": str(exc)[:200]}


def split_text(text: str, size=4000) -> list[str]:
    remaining = str(text).strip() or "(sem conteúdo)"
    chunks = []
    while len(remaining) > size:
        cut = remaining.rfind("\n", 0, size)
        if cut < size // 2:
            cut = size
        chunks.append(remaining[:cut])
        remaining = remaining[cut:].lstrip("\n")
    chunks.append(remaining)
    return chunks


def send_message(chat_id, text) -> None:
    # During update processing, capture outbound messages so state and outbox can be
    # persisted together before any network delivery is attempted.
    outbox = getattr(UPDATE_CONTEXT, "outbox", None)
    if outbox is not None:
        message_text = str(text).strip()
        if message_text and not message_text.startswith(("⚡ Processando", "⚡ Analisando")):
            for chunk in split_text(message_text):
                outbox.append({"chat_id": chat_id, "text": chunk, "delivered": False})
        return
    for chunk in split_text(text):
        result = tg("sendMessage", request_timeout=20, chat_id=chat_id, text=chunk)
        if not result.get("ok") and result.get("error_code") == 429:
            retry = result.get("parameters", {}).get("retry_after", 2)
            time.sleep(min(max(int(retry), 1), 10))
            result = tg("sendMessage", request_timeout=20, chat_id=chat_id, text=chunk)
        if not result.get("ok"):
            log.error("sendMessage falhou; update não será confirmado: %s", result.get("description"))
            raise RuntimeError("Telegram sendMessage failed")


def _ai_messages(user_prompt: str) -> list[dict[str, str]]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]


def _ask_claude(user_prompt: str) -> str:
    api_key = os.getenv("ANTHROPIC_API_KEY", "").strip()
    model = os.getenv("ANTHROPIC_MODEL", "").strip()
    if not api_key or not model:
        raise RuntimeError("Claude não configurado")
    response = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": model,
            "max_tokens": 1600,
            "temperature": 0.2,
            "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": user_prompt}],
        },
        timeout=45,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"Claude HTTP {response.status_code}")
    payload = response.json()
    answer = "\\n".join(
        block.get("text", "") for block in payload.get("content", [])
        if isinstance(block, dict) and block.get("type") == "text"
    ).strip()
    if not answer:
        raise RuntimeError("Claude retornou resposta vazia")
    return answer


def _ask_openrouter(user_prompt: str) -> str:
    api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    model = os.getenv("OPENROUTER_MODEL", "").strip()
    if not api_key or not model:
        raise RuntimeError("OpenRouter não configurado")
    client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=api_key,
        timeout=45.0,
        max_retries=0,
    )
    completion = client.chat.completions.create(
        model=model,
        messages=_ai_messages(user_prompt),
        temperature=0.2,
        max_tokens=1600,
    )
    answer = (completion.choices[0].message.content or "").strip()
    if not answer:
        raise RuntimeError("OpenRouter retornou resposta vazia")
    return answer


def ask_ai(user_prompt: str) -> str:
    providers = []
    if GROQ_API_KEY and client_groq is not None:
        providers.append(("Groq", lambda: client_groq.chat.completions.create(
            model=GROQ_MODEL,
            messages=_ai_messages(user_prompt),
            temperature=0.2,
            max_completion_tokens=1600,
        ).choices[0].message.content or ""))
    if os.getenv("ANTHROPIC_API_KEY", "").strip() and os.getenv("ANTHROPIC_MODEL", "").strip():
        providers.append(("Claude", lambda: _ask_claude(user_prompt)))
    if os.getenv("OPENROUTER_API_KEY", "").strip() and os.getenv("OPENROUTER_MODEL", "").strip():
        providers.append(("OpenRouter", lambda: _ask_openrouter(user_prompt)))

    if not providers:
        return (
            "A IA não está configurada. Configure GROQ_API_KEY, "
            "ANTHROPIC_API_KEY + ANTHROPIC_MODEL ou OPENROUTER_API_KEY + OPENROUTER_MODEL."
        )

    failures = []
    for name, call_provider in providers:
        try:
            answer = str(call_provider()).strip()
            if answer:
                log.info("Provedor de IA respondeu: %s", name)
                return answer
            raise RuntimeError("resposta vazia")
        except Exception as exc:
            failures.append(name)
            # Log provider and exception type only; never log prompts, answers or credentials.
            log.warning("Falha no provedor de IA %s (%s)", name, type(exc).__name__)

    log.error("Todos os provedores de IA configurados falharam: %s", ", ".join(failures))
    return "Não consegui consultar a IA agora. Tente novamente em instantes."


def too_fast(uid) -> bool:
    now = time.monotonic()
    key = str(uid)
    with AI_CALLS_LOCK:
        last = LAST_AI_CALL.get(key, 0.0)
        if now - last < APP_CONFIG["min_seconds_between_ai_calls"]:
            return True
        LAST_AI_CALL[key] = now
        return False


def start_project(user) -> str:
    plan = user.get("plan", "gratuito")
    if plan not in APP_CONFIG["plans"]:
        plan = "gratuito"
        user["plan"] = plan
    limit = APP_CONFIG["plans"][plan]["limits"]["projects"]
    if len(user["projects"]) >= limit:
        return f"Seu plano permite {limit} projeto(s), e o limite foi atingido. Veja /planos."
    user["project"] = {}
    user["state"] = {"flow": "project", "index": 0}
    save_db()
    return (f"Vamos estruturar seu projeto por etapas. {APP_CONFIG['privacy_notice']}\n"
            f"(Envie /cancelar para sair.)\n\n1/{len(QUESTIONS)} — {QUESTIONS[0][1]}")


def answer_project(user, answer: str) -> str:
    state = user.get("state") or {}
    index = int(state.get("index", 0))
    if index < 0 or index >= len(QUESTIONS):
        user["state"], user["project"] = None, {}
        save_db()
        return "O fluxo foi reiniciado por segurança. Use /novo_projeto para começar novamente."
    field, _ = QUESTIONS[index]
    user["project"][field] = answer[:APP_CONFIG["max_message_chars"]]
    index += 1
    if index < len(QUESTIONS):
        user["state"]["index"] = index
        save_db()
        return f"{index + 1}/{len(QUESTIONS)} — {QUESTIONS[index][1]}"
    finished = deepcopy(user["project"])
    finished["created_at"] = utc_now()
    user["projects"].append(finished)
    user["project"], user["state"] = {}, None
    save_db()
    audit("project_created", user["telegram_user_id"], {"nome": finished.get("nome")})
    return "Projeto registrado com sucesso! Use /diagnostico para a análise técnica e comercial."


def generate_diagnosis(user) -> str:
    if not user["projects"]:
        return "Ainda não há projeto registrado. Use /novo_projeto."
    project = {k: v for k, v in user["projects"][-1].items() if k != "created_at"}
    return ask_ai(
        "Analise este projeto/demanda e forneça diagnóstico técnico e comercial, riscos, próximos passos "
        "e sugestões. Diferencie fatos de hipóteses e não invente informações:\n"
        + json.dumps(project, ensure_ascii=False, indent=2)
    )


def help_text() -> str:
    return (
        f"{APP_CONFIG['brand_name']}\n\n"
        "/novo_projeto — Iniciar novo projeto ou atendimento\n"
        "/diagnostico — Análise técnica e comercial via IA\n"
        "/planos — Consultar planos e limites\n"
        "/cancelar — Cancelar o preenchimento atual\n"
        "/ajuda — Exibir comandos disponíveis\n\n"
        "Você também pode escrever uma dúvida diretamente aqui."
    )


def plans_text(user) -> str:
    lines = ["Planos disponíveis:\n"]
    for key, plan in APP_CONFIG["plans"].items():
        limits = plan["limits"]
        marker = "  ← seu plano" if key == user.get("plan") else ""
        lines.append(f"• {plan['label']}: {limits['projects']} projeto(s), "
                     f"{limits['landingpages_month']} landing page(s)/mês{marker}")
    return "\n".join(lines)


def handle_update(update: dict) -> None:
    message = update.get("message")
    if not message or not message.get("text"):
        return
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    uid, chat_id = sender.get("id"), chat.get("id")
    incoming = message["text"].strip()
    if uid is None or chat_id is None or not incoming:
        return
    if chat.get("type") != "private":
        send_message(chat_id, "Por segurança, use o bot em conversa privada.")
        return

    # Serializa mensagens do mesmo usuário; usuários diferentes podem ser atendidos em paralelo.
    with user_lock(uid):
        user = get_user(uid)
        state = user.get("state") or {}
        command = incoming.split()[0].split("@")[0].lower() if incoming.startswith("/") else None

        if command == "/start":
            user["consent_notice_seen"] = True
            save_db()
            send_message(chat_id, f"Olá! Sou o assistente da Plataforma Cultural & Dantas Wats.\n\n{help_text()}")
        elif command in ("/ajuda", "/help"):
            send_message(chat_id, help_text())
        elif command == "/planos":
            send_message(chat_id, plans_text(user))
        elif command == "/cancelar":
            user["state"], user["project"] = None, {}
            save_db()
            send_message(chat_id, "Preenchimento cancelado. Use /novo_projeto quando quiser recomeçar.")
        elif command == "/novo_projeto":
            send_message(chat_id, start_project(user))
        elif command == "/diagnostico":
            if not user["projects"]:
                send_message(chat_id, "Ainda não há projeto registrado. Use /novo_projeto.")
            elif too_fast(uid):
                send_message(chat_id, "Aguarde alguns segundos antes de pedir outra análise.")
            else:
                send_message(chat_id, "⚡ Analisando com inteligência artificial...")
                audit("diagnosis", uid)
                send_message(chat_id, generate_diagnosis(user))
        elif command is not None:
            send_message(chat_id, "Comando desconhecido. Use /ajuda.")
        elif state.get("flow") == "project":
            send_message(chat_id, answer_project(user, incoming))
        else:
            if too_fast(uid):
                send_message(chat_id, "Aguarde alguns segundos antes de enviar outra pergunta.")
                return
            send_message(chat_id, "⚡ Processando sua demanda...")
            audit("free_chat", uid)
            send_message(chat_id, ask_ai(incoming[:APP_CONFIG["max_message_chars"]]))


def deliver_update_outbox(update_key: str) -> None:
    """Deliver each persisted chunk and record its confirmation independently."""
    while True:
        with DB_LOCK:
            receipt = DB["processed_updates"][update_key]
            pending_index = next(
                (i for i, item in enumerate(receipt.get("outbox", [])) if not item.get("delivered", False)),
                None,
            )
            if pending_index is None:
                receipt["delivered"] = True
                save_json(DATA_FILE, DB)
                return
            item = receipt["outbox"][pending_index]

        result = tg("sendMessage", request_timeout=20, chat_id=item["chat_id"], text=item["text"])
        if not result.get("ok") and result.get("error_code") == 429:
            retry = result.get("parameters", {}).get("retry_after", 2)
            time.sleep(min(max(int(retry), 1), 10))
            result = tg("sendMessage", request_timeout=20, chat_id=item["chat_id"], text=item["text"])
        if not result.get("ok"):
            log.error("sendMessage falhou; update não será confirmado: %s", result.get("description"))
            raise RuntimeError("Telegram sendMessage failed")

        with DB_LOCK:
            DB["processed_updates"][update_key]["outbox"][pending_index]["delivered"] = True
            save_json(DATA_FILE, DB)


def process_update_safe(update: dict) -> bool:
    """Persist update effects and its outbound outbox before acknowledging Telegram."""
    update_id = update.get("update_id")
    if update_id is None:
        log.error("Update sem update_id; não será confirmado")
        return False
    key = str(update_id)
    with DB_LOCK:
        receipt = DB.setdefault("processed_updates", {}).get(key)
    if receipt is not None:
        if receipt.get("delivered", False):
            return True
        try:
            deliver_update_outbox(key)
            return True
        except Exception:
            log.exception("Falha ao reenviar outbox do update_id=%s", update_id)
            return False

    message = update.get("message") or {}
    sender = message.get("from") or {}
    uid_key = str(sender["id"]) if sender.get("id") is not None else None
    with DB_LOCK:
        had_user = uid_key in DB["users"] if uid_key is not None else False
        user_snapshot = deepcopy(DB["users"].get(uid_key)) if had_user else None
        referrals_snapshot = deepcopy(DB["referrals"]) if not had_user else None
    UPDATE_CONTEXT.defer_save = True
    UPDATE_CONTEXT.outbox = []
    try:
        handle_update(update)
        outbox = deepcopy(UPDATE_CONTEXT.outbox)
        UPDATE_CONTEXT.defer_save = False
        UPDATE_CONTEXT.outbox = None
        with DB_LOCK:
            DB.setdefault("processed_updates", {})[key] = {
                "completed_at": utc_now(),
                "delivered": False,
                "outbox": outbox,
            }
            save_json(DATA_FILE, DB)
    except Exception:
        UPDATE_CONTEXT.defer_save = False
        UPDATE_CONTEXT.outbox = None
        with DB_LOCK:
            # Roll back only this sender's state; never overwrite other users' concurrent work.
            if uid_key is not None:
                if had_user:
                    DB["users"][uid_key] = user_snapshot
                else:
                    DB["users"].pop(uid_key, None)
                    if referrals_snapshot is not None:
                        DB["referrals"].clear()
                        DB["referrals"].update(referrals_snapshot)
        log.exception("Falha ao processar update_id=%s; update continuará pendente", update_id)
        return False

    try:
        deliver_update_outbox(key)
        return True
    except Exception:
        log.exception("Entrega pendente para update_id=%s; resposta ficou em outbox durável", update_id)
        return False


def process_updates_sequentially(updates: list[dict], offset: int | None = None) -> int | None:
    """Advance offset only after each update has completed successfully."""
    for update in updates:
        if not process_update_safe(update):
            break
        offset = update["update_id"] + 1
    return offset


def run_bot() -> None:
    record_poll_health("starting", authenticated=False)
    if not TELEGRAM_BOT_TOKEN:
        record_poll_health("configuration_error", authenticated=False)
        raise SystemExit("Configuração ausente: defina TELEGRAM_BOT_TOKEN nas variáveis de ambiente.")
    if not GROQ_API_KEY:
        log.warning("GROQ_API_KEY não configurada: comandos básicos funcionam, mas a IA ficará indisponível.")

    me = tg("getMe", request_timeout=20)
    if not me.get("ok"):
        record_poll_health("telegram_auth_failed", authenticated=False, error_code=me.get("error_code"))
        raise SystemExit(f"Telegram não autenticou o bot: {me.get('description', 'erro desconhecido')}")
    record_poll_health("connecting", authenticated=True)
    username = me.get("result", {}).get("username", "desconhecido")

    webhook = tg("deleteWebhook", request_timeout=20, drop_pending_updates=False)
    if not webhook.get("ok"):
        log.warning("Não foi possível remover webhook: %s", webhook.get("description"))
    commands = [
        {"command": "start", "description": "Iniciar o bot"},
        {"command": "novo_projeto", "description": "Iniciar novo projeto"},
        {"command": "diagnostico", "description": "Análise técnica e comercial"},
        {"command": "planos", "description": "Ver planos e limites"},
        {"command": "cancelar", "description": "Cancelar preenchimento"},
        {"command": "ajuda", "description": "Ver comandos"},
    ]
    tg("setMyCommands", request_timeout=20, commands=commands)
    log.info("Bot iniciado: @%s", username)

    offset = None
    with ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="telegram-update") as pool:
        while not STOP.is_set():
            try:
                params = {"timeout": 25, "allowed_updates": ["message"]}
                if offset is not None:
                    params["offset"] = offset
                data = tg("getUpdates", request_timeout=35, **params)
                if not data.get("ok"):
                    code = data.get("error_code")
                    log.error("getUpdates falhou (%s): %s", code, data.get("description"))
                    if code == 409:
                        record_poll_health("polling_conflict", authenticated=True, error_code=code)
                        log.error("Conflito de polling: outro processo ou webhook está usando este bot.")
                        time.sleep(10)
                    elif code in (401, 404):
                        record_poll_health("telegram_auth_failed", authenticated=False, error_code=code)
                        raise SystemExit("Token inválido/revogado. Gere um novo no @BotFather.")
                    else:
                        record_poll_health("polling_degraded", authenticated=True, error_code=code)
                        time.sleep(5)
                    continue
                record_poll_health(
                    "polling",
                    authenticated=True,
                    error_code=None,
                    successful_poll=True,
                )
                offset = process_updates_sequentially(data.get("result", []), offset)
            except KeyboardInterrupt:
                log.info("Encerramento solicitado.")
                STOP.set()
            except SystemExit:
                raise
            except Exception:
                record_poll_health("polling_degraded", authenticated=True)
                log.exception("Erro inesperado no loop de polling")
                time.sleep(3)


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        raise SystemExit("Configuração ausente: defina TELEGRAM_BOT_TOKEN nas variáveis de ambiente do serviço.")
    if not GROQ_API_KEY:
        log.warning("GROQ_API_KEY ausente: comandos sem IA funcionarão, mas análises e respostas de IA não.")
    log.info("Iniciando serviço; modelo Groq=%s; diretório de dados=%s", GROQ_MODEL, BASE_DIR)
    http_thread = threading.Thread(target=run_http_server, name="health-http", daemon=True)
    http_thread.start()
    try:
        run_bot()
    finally:
        STOP.set()
        log.info("Encerramento do bot concluído")


if __name__ == "__main__":
    main()
