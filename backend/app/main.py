"""
RHC Marketing Assistant - Main Application
"""
import json
import uuid
import hmac
import hashlib
import base64
import re
import time
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from typing import List, Dict, Optional, Any
import os
import sys
import queue
import threading
import uvicorn
from datetime import datetime, timezone, timedelta
import asyncio

# Optional imports
try:
    from app.feishu_client import feishu
except ImportError:
    feishu = None

try:
    from app.models import (
        CopyRequest, CopyResponse,
        ComposeRequest, ComposeResponse,
        ProductUpsertRequest
    )
except ImportError:
    class CopyRequest(BaseModel):
        product_id: str = ""
        target_language: str = "en"
        tone: str = "professional"
        product_model: str = ""
        platform: str = ""
        language: str = ""
        extra_keywords: str = ""

    class CopyResponse(BaseModel):
        title: str = ""
        body: str = ""
        hashtags: List[str] = []

    class ComposeRequest(BaseModel):
        animal: str = ""
        product_id: str = ""
        style: str = "professional"
        text: str = ""
        mode: str = ""
        prompt: str = ""
        ai_background: bool = False
        ai_prompt: str = ""
        ai_style: str = ""

    class ComposeResponse(BaseModel):
        composed_image_url: str = ""
        copy: Dict[str, Any] = {}
        animal_image_url: str = ""

    class ProductUpsertRequest(BaseModel):
        product_model: str = ""
        product_name: str = ""
        category: str = ""
        main_selling_point: str = ""
        product_image_url: str = ""
        price_tier: str = ""
        status: str = "active"

try:
    from app.llm import generate_copy
except ImportError:
    def generate_copy(product_id: str, target_language: str = "en", tone: str = "professional"):
        return {"title": "Coming Soon", "body": "LLM module not deployed", "hashtags": []}

try:
    from app.config import settings
except ImportError:
    class Settings:
        coze_pat: str = os.getenv("COZE_PAT", "")
        coze_workflow_id: str = os.getenv("COZE_WORKFLOW_ID", "")
        coze_lead_score_workflow_id: str = os.getenv("COZE_LEAD_SCORE_WORKFLOW_ID", "7685777171490930688")
        coze_email_workflow_id: str = os.getenv("COZE_EMAIL_WORKFLOW_ID", "7685799159194239002")
        openai_base_url: str = os.getenv("OPENAI_BASE_URL", "https://api.deepseek.com/v1")
        openai_text_model: str = os.getenv("OPENAI_TEXT_MODEL", "deepseek-chat")
        smtp_host: str = os.getenv("SMTP_HOST", "smtp.exmail.qq.com")
        smtp_port: int = int(os.getenv("SMTP_PORT", "587"))
        smtp_user: str = os.getenv("SMTP_USER", "ellachen@rhcmed.com")
        smtp_password: str = os.getenv("SMTP_PASSWORD", "h4zJZ47A688cW6t9")
        smtp_from_name: str = os.getenv("SMTP_FROM_NAME", "RHC Veterinary Medical")
    settings = Settings()

app = FastAPI(title="RHC Marketing Assistant", version="1.0.0")

# ============================================================
# 认证系统 (Auth)
# ============================================================
_secret_key = os.getenv("RHC_SECRET_KEY")
if _secret_key is None or not _secret_key.strip():
    raise RuntimeError("环境变量 RHC_SECRET_KEY 未设置")
SECRET_KEY = _secret_key.strip()
TOKEN_EXPIRY = 24 * 60 * 60  # 24 hours

# 兜底账号：飞书多维表格不可用（网络/凭证/限流）时使用，保证系统不会被锁死。
# 正常账号数据源为飞书「系统账号」表（见下方 _load_users 相关逻辑）。
_fallback_admin_password = os.getenv("RHC_FALLBACK_ADMIN_PASSWORD")
if _fallback_admin_password is None or not _fallback_admin_password.strip():
    raise RuntimeError("环境变量 RHC_FALLBACK_ADMIN_PASSWORD 未设置")
USERS = {
    "ella": {
        "password": _fallback_admin_password.strip(),
        "role": "sysadmin",
        "name": "Ella",
    },
}

def _create_token(username: str) -> str:
    """Create a simple signed token: base64(json(payload)).signature"""
    payload = {
        "user": username,
        "exp": int(time.time()) + TOKEN_EXPIRY,
    }
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()
    sig = hmac.new(SECRET_KEY.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
    return f"{payload_b64}.{sig}"

def _verify_token(token: str) -> Optional[dict]:
    """Verify token and return user info, or None if invalid/expired."""
    try:
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_b64, sig = parts
        expected_sig = hmac.new(SECRET_KEY.encode(), payload_b64.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        payload = json.loads(base64.urlsafe_b64decode(payload_b64))
        if payload.get("exp", 0) < time.time():
            return None
        username = payload.get("user")
        if not username:
            return None
        # 角色/姓名从当前用户源（飞书表优先，失败回退 USERS）取，
        # 以便在飞书表中修改角色后，已签发的 token 也能拿到最新角色。
        users = _get_users()
        u = users.get(username)
        if u:
            return _public_user(username, u)
        return None
    except Exception:
        return None

def _get_token_from_request(request: Request) -> Optional[str]:
    """Extract token from Authorization header or cookie."""
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:]
    # Check cookie
    cookie_token = request.cookies.get("rhc_auth_token")
    if cookie_token:
        return cookie_token
    return None

def _require_login(request: Request):
    """任意已登录角色即可。缺失或无效 token 在产生副作用前返回 401。"""
    token = _get_token_from_request(request)
    if not token or not _verify_token(token):
        return JSONResponse({"ok": False, "message": "未登录"}, status_code=401)
    return None

# 账号三档。viewer 是存量观察者行，表内不改，登录后按 admin 档验收。
# 其余认不出的角色值按 sales。
MANAGER_ROLES = ("sysadmin", "admin")
ACCOUNT_ROLES = ("sysadmin", "admin", "sales")

def _raw_role(user_info) -> str:
    return str((user_info or {}).get("role") or "").strip().lower()


def _can_batch_import(user_info) -> bool:
    return _raw_role(user_info) in ("sysadmin", "admin", "sales")


def _can_assign_claimer(user_info) -> bool:
    return _raw_role(user_info) in ("sysadmin", "admin")


def canonical_role(raw) -> str:
    role = str(raw or "").strip().lower()
    if role in ACCOUNT_ROLES:
        return role
    if role == "viewer":
        return "admin"
    return "sales"

def _require_role(user_info, allowed, message):
    """角色判断只走这里。未登录 401，角色不在允许集合内 403。"""
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    if canonical_role(user_info.get("role")) not in allowed:
        return JSONResponse({"ok": False, "message": message}, status_code=403)
    return None

def _reject_viewer(user_info):
    """旧观察者只读。角色归一后不再出现 viewer，业务写接口保留调用、不再拦截三档。"""
    if user_info and canonical_role(user_info.get("role")) == "viewer":
        return JSONResponse({"ok": False, "message": "观察者只读"}, status_code=403)
    return None

def _require_admin_user(user_info):
    """管理接口：系统管理员与管理员。未登录 401，其余 403。"""
    return _require_role(user_info, MANAGER_ROLES, "需要管理员权限")

def _auth_display_name(user_info) -> str:
    """认领、释放、私海身份只取登录用户姓名，不采用客户端传入的名字。"""
    if not user_info:
        return ""
    return (user_info.get("name") or user_info.get("username") or "").strip()

def _mask_mailbox_code(code) -> str:
    """授权码只回显掩码。短于等于 4 位全掩码，否则保留尾四位。"""
    text = str(code or "").strip()
    if not text:
        return ""
    if len(text) <= 4:
        return "********"
    return "********" + text[-4:]

def _mailbox_code_kept(submitted, stored) -> bool:
    """空串、纯星号或与当前掩码一致时，保留已存授权码。"""
    text = str(submitted or "").strip()
    stored_text = str(stored or "").strip()
    if not text or set(text) <= {"*"}:
        return True
    return bool(stored_text) and text == _mask_mailbox_code(stored_text)

def _mailbox_public(user) -> dict:
    address = str((user or {}).get("email_address") or "").strip()
    code = str((user or {}).get("email_auth_code") or "").strip()
    return {
        "email_bound": bool(address and code),
        "email_address": address,
        "email_auth_masked": _mask_mailbox_code(code),
    }

def _public_user(username, user) -> dict:
    info = {
        "username": username,
        "role": (user or {}).get("role") or "sales",
        "name": (user or {}).get("name") or username,
    }
    info.update(_mailbox_public(user))
    return info

class LoginRequest(BaseModel):
    username: str = ""
    password: str = ""

@app.post("/api/auth/login")
async def api_auth_login(req: LoginRequest):
    username = req.username.strip()
    password = req.password.strip()
    if not username or not password:
        return JSONResponse({"ok": False, "message": "请输入用户名和密码"})
    # 账号来自飞书「系统账号」表（60秒内存缓存）；飞书故障时回退兜底 USERS
    users = _get_users()
    user = users.get(username)
    if (not user or user["password"] != password):
        # 登录失败时强制刷新一次账号缓存再判（覆盖「刚在飞书表里新增账号/改密码」
        # 但缓存尚未过期的场景）；仍失败则返回错误
        users = _get_users(force_refresh=True)
        user = users.get(username)
    if not user or user["password"] != password:
        return JSONResponse({"ok": False, "message": "用户名或密码错误"})
    if not user.get("enabled", True):
        return JSONResponse({"ok": False, "message": "该账号已停用，请联系管理员"})
    token = _create_token(username)
    resp = JSONResponse({
        "ok": True,
        "token": token,
        "user": _public_user(username, user),
    })
    # Also set cookie for convenience
    resp.set_cookie(
        key="rhc_auth_token",
        value=token,
        max_age=TOKEN_EXPIRY,
        httponly=False,
        samesite="lax",
    )
    return resp

@app.get("/api/auth/me")
async def api_auth_me(request: Request):
    token = _get_token_from_request(request)
    if not token:
        return JSONResponse({"ok": False, "message": "未登录"}, status_code=401)
    user_info = _verify_token(token)
    if not user_info:
        return JSONResponse({"ok": False, "message": "登录已过期"}, status_code=401)
    return {"ok": True, "user": user_info}

@app.post("/api/auth/logout")
async def api_auth_logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie("rhc_auth_token")
    return resp


@app.middleware("http")
async def no_cache_middleware(request, call_next):
    # HTML 走 ETag 协商缓存；数据快照仍禁止缓存。API 不在这里加缓存头。
    resp = await call_next(request)
    path = request.url.path
    if path.endswith("snapshot.json"):
        resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
    elif path.endswith(".html") or path == "/":
        # 协商缓存。StaticFiles 已按 mtime+size 的 MD5 写强 ETag，并带 Last-Modified。
        # no-cache 要求每次向服务器确认：文件没变时 If-None-Match 命中，回 304 空体。
        # 部署更新文件后 mtime/size 变，ETag 变，浏览器重新下载。API 不走这里。
        resp.headers["Cache-Control"] = "no-cache"
    # Starlette 只给 text/* 加 charset。application/json 不带字符集时，
    # 浏览器会按 GBK 解读 UTF-8 正文，中文变成乱码。所有 JSON 接口在这里统一补上。
    ctype = resp.headers.get("content-type", "")
    if ctype.startswith("application/json") and "charset=" not in ctype.lower():
        resp.headers["content-type"] = "application/json; charset=utf-8"
    return resp

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.get("/api/health")
async def api_health():
    return {"status": "ok"}

class ChatRequest(BaseModel):
    message: str = ""


def _openai_chat_complete(api_key: str, base_url: str, model: str, message: str) -> str:
    """OpenAI 兼容 /chat/completions。超时 60 秒，失败抛异常，由调用方返回非 200。"""
    import httpx
    with httpx.Client(timeout=60) as client:
        resp = client.post(
            f"{base_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": model,
                "messages": [{"role": "user", "content": message}],
                "temperature": 0.4,
            },
        )
    if resp.status_code != 200:
        raise RuntimeError(f"LLM HTTP {resp.status_code}")
    content = resp.json()["choices"][0]["message"]["content"]
    text = str(content or "").strip()
    if not text:
        raise RuntimeError("LLM 返回空内容")
    return text


@app.post("/api/chat")
async def api_chat(req: ChatRequest):
    """邮件助手把整段提示词放在 message 里。成功时返回 {reply: 模型原文}。
    前端 generateMail 依次读 reply/message/response/answer/text，失败（非 200）走本地模板。"""
    message = (req.message or "").strip()
    if not message:
        return JSONResponse({"ok": False, "message": "提示词不能为空"}, status_code=400)
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    base_url = os.getenv("OPENAI_BASE_URL", "").strip().rstrip("/")
    model = os.getenv("TEXT_MODEL", "").strip()
    if not api_key or not base_url or not model:
        return JSONResponse({"ok": False, "message": "模型未配置"}, status_code=503)
    try:
        reply = await asyncio.wait_for(
            asyncio.to_thread(_openai_chat_complete, api_key, base_url, model, message),
            timeout=60,
        )
    except Exception as e:
        print(f"[chat] 模型调用失败: {type(e).__name__}")
        return JSONResponse({"ok": False, "message": "模型调用失败"}, status_code=502)
    return {"reply": reply}

@app.get("/api/judge-version")
async def api_judge_version():
    from app.judge.judge_v30 import JUDGE_VERSION
    return {"JUDGE_VERSION": JUDGE_VERSION}

@app.post("/api/copy/generate", response_model=CopyResponse)
async def api_copy_generate(req: CopyRequest):
    try:
        result = generate_copy(
            product_id=req.product_id,
            target_language=req.target_language,
            tone=req.tone,
            product_model=req.product_model,
            platform=req.platform,
            language=req.language,
            extra_keywords=req.extra_keywords
        )
        return CopyResponse(
            title=result.get("title", ""),
            body=result.get("body", ""),
            hashtags=result.get("hashtags", [])
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/compose")
async def api_compose(req: ComposeRequest):
    try:
        # Handle mode-based routing
        mode = getattr(req, 'mode', '') or ''
        if mode == 'animal_cutout':
            from app.composer import generate_animal_cutout
            prompt = getattr(req, 'prompt', '') or ''
            result = generate_animal_cutout(prompt=prompt)
            if result.get("status") == "failed" or not result.get("image_url"):
                raise HTTPException(status_code=502, detail=(result.get("error", "") or "动物素材生成失败，请稍后重试").replace("502: ", ""))
            return {"image_url": result.get("image_url", ""), "status": result.get("status", "success")}
        elif mode == 'background' or getattr(req, 'ai_background', False):
            from app.composer import generate_ai_background
            ai_prompt = getattr(req, 'ai_prompt', '') or getattr(req, 'text', '') or ''
            ai_style = getattr(req, 'ai_style', '') or getattr(req, 'style', 'professional') or 'professional'
            result = generate_ai_background(prompt=ai_prompt, style=ai_style)
            return result
        else:
            from app.composer import compose_image
            result = compose_image(
                animal=req.animal,
                text=req.text,
                style=req.style
            )
            return ComposeResponse(**result)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/ai-background")
async def api_ai_background(req: ComposeRequest):
    try:
        from app.composer import generate_ai_background
        result = generate_ai_background(
            prompt=req.text,
            style=req.style
        )
        return result
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/animal-image")
async def api_animal_image(animal: str):
    try:
        from app.composer import search_animal_image
        url = search_animal_image(animal)
        return {"animal": animal, "image_url": url}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/animals")
async def api_animals_list():
    return {"items": ["cat", "dog", "rabbit", "horse", "cow", "sheep", "goat", "pig"]}

FEISHU_AID = os.getenv("FEISHU_APP_ID", "")
FEISHU_ASE = os.getenv("FEISHU_APP_SECRET", "")
FEISHU_ATK = os.getenv("FEISHU_APP_TOKEN", "")
FEISHU_TID = os.getenv("FEISHU_TABLE_ID", "")

def _feishu_token():
    import urllib.request as _ur
    tr = _ur.Request(
        "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
        data=json.dumps({"app_id": FEISHU_AID, "app_secret": FEISHU_ASE}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with _ur.urlopen(tr, timeout=10) as r:
        return json.loads(r.read()).get("tenant_access_token")

def _feishu_headers():
    return {"Authorization": f"Bearer {_feishu_token()}", "Content-Type": "application/json"}

def _tv(v):
    if v is None: return ""
    if isinstance(v, list): return ", ".join(str(x.get("text", x) if isinstance(x, dict) else x) for x in v)
    if isinstance(v, dict): return v.get("text", str(v))
    return str(v)

def _person_key(s) -> str:
    return "".join(str(s or "").split()).casefold()

def _is_record_claimer(user_info, fields) -> bool:
    """当前登录人是否为该线索的认领人。姓名比较与私海池一致。"""
    me = _person_key(_auth_display_name(user_info))
    if not me:
        return False
    if _tv(fields.get("认领状态")).strip() != "已认领":
        return False
    return _person_key(_tv(fields.get("认领人"))) == me

# ============================================================
# 系统账号表（飞书多维表格数据源，替代硬编码 USERS）
# 用户可直接在飞书表「系统账号」中增删账号；表结构不存在时自动建表+种子数据。
# TODO: 演示阶段密码明文存储，正式版需改为哈希存储（如 bcrypt）。
# ============================================================
ACCOUNT_TABLE_NAME = "系统账号"
_ACCOUNT_CACHE_TTL = 60  # 账号列表内存缓存秒数，避免每次登录都调飞书 API

_account_table_id = None
_account_mailbox_ready = False
_users_cache = {"data": None, "ts": 0.0}

def _feishu_api(method, path, payload=None, timeout=15):
    """统一的飞书 API 请求（沿用项目现有 urllib 风格，不引入新依赖）。"""
    import urllib.request as _ur
    import urllib.error as _ue
    url = f"https://open.feishu.cn/open-apis{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    rq = _ur.Request(url, data=data, headers=_feishu_headers(), method=method)
    try:
        with _ur.urlopen(rq, timeout=timeout) as r:
            return json.loads(r.read())
    except _ue.HTTPError as e:
        # 读取错误响应体，便于日志定位（凭证失效/限流/参数错误等）
        detail = ""
        try:
            detail = e.read().decode()[:300]
        except Exception:
            pass
        raise RuntimeError(f"feishu api {method} {path} -> HTTP {e.code}: {detail}")

def _ensure_account_table():
    """确保多维表中存在「系统账号」表，返回 table_id；不存在则自动创建。"""
    global _account_table_id
    if _account_table_id:
        return _account_table_id
    if not FEISHU_ATK:
        raise RuntimeError("FEISHU_APP_TOKEN 未配置")
    # 1) 列出多维表下所有数据表，按名字查找
    resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables?page_size=100")
    for t in resp.get("data", {}).get("items", []):
        if t.get("name") == ACCOUNT_TABLE_NAME:
            _account_table_id = t.get("table_id")
            return _account_table_id
    # 2) 不存在则创建（主字段为第一个 field：用户名，文本类型）
    fields = [
        {"field_name": "用户名", "type": 1},  # 文本（主字段）
        {"field_name": "密码", "type": 1},    # 文本；TODO: 正式版改为加密存储
        {"field_name": "姓名", "type": 1},    # 文本
        {"field_name": "角色", "type": 3,     # 单选
         "property": {"options": [
             {"name": "sysadmin"}, {"name": "admin"}, {"name": "sales"}, {"name": "viewer"}]}},
        {"field_name": "启用", "type": 3,     # 单选：是/否
         "property": {"options": [{"name": "是"}, {"name": "否"}]}},
        {"field_name": "email_address", "type": 1},
        {"field_name": "email_auth_code", "type": 1},
        {"field_name": "负责市场", "type": 1},
    ]
    resp = _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables",
                       {"table": {"name": ACCOUNT_TABLE_NAME,
                                  "default_view_name": "账号列表",
                                  "fields": fields}})
    _account_table_id = resp.get("data", {}).get("table_id")
    if not _account_table_id:
        raise RuntimeError(f"创建「{ACCOUNT_TABLE_NAME}」表失败: {resp}")
    print(f"[auth] 已创建飞书账号表「{ACCOUNT_TABLE_NAME}」")
    return _account_table_id

def _ensure_account_mailbox_fields(tid):
    """账号表补邮箱地址、邮箱授权码和负责市场。已有则跳过，不改已有字段。"""
    global _account_mailbox_ready
    if _account_mailbox_ready:
        return
    resp = _feishu_api(
        "GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields?page_size=100")
    names = {f.get("field_name", "") for f in resp.get("data", {}).get("items", [])}
    for name in ("email_address", "email_auth_code", "负责市场"):
        if name in names:
            continue
        _feishu_api(
            "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields",
            {"field_name": name, "type": 1})
        print(f"[auth] 账号表补字段 {name}")
    _account_mailbox_ready = True

def _seed_accounts_if_empty(tid):
    """表为空时写入种子账号（与兜底 USERS 一致：ella / Ella / sysadmin / 启用）。"""
    resp = _feishu_api(
        "GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=1")
    if resp.get("data", {}).get("total", 0) > 0 or resp.get("data", {}).get("items"):
        return
    fields = {"用户名": "ella", "密码": USERS["ella"]["password"], "姓名": "Ella",
              "角色": "sysadmin", "启用": "是"}
    _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
                {"fields": fields})
    print("[auth] 账号表为空，已写入种子账号 ella/sysadmin")

def _fetch_users_from_feishu():
    """从飞书「系统账号」表读取全部账号，返回 {username: {password,role,name,enabled}}。"""
    tid = _ensure_account_table()
    _ensure_account_mailbox_fields(tid)
    _seed_accounts_if_empty(tid)
    users = {}
    page_token = None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=100"
        if page_token:
            path += f"&page_token={page_token}"
        resp = _feishu_api("GET", path)
        data = resp.get("data", {})
        for it in data.get("items", []):
            fl = it.get("fields", {})
            username = _tv(fl.get("用户名")).strip()
            if not username:
                continue
            # 单选字段读取值可能是 {"text": "admin"} 结构，统一用 _tv 归一
            raw_role = _tv(fl.get("角色")).strip()
            role = canonical_role(raw_role)
            known = raw_role.lower() in ACCOUNT_ROLES or raw_role.lower() == "viewer"
            if raw_role and not known:
                print(f"[auth] 警告: 账号 {username} 的角色「{raw_role}」无法识别，已按 sales 对待")
            enabled = _tv(fl.get("启用")).strip()
            users[username] = {
                "password": _tv(fl.get("密码")),
                "role": role,
                "name": _tv(fl.get("姓名")) or username,
                # 单选「启用」未填写时默认视为启用；仅明确为「否」才停用
                "enabled": enabled != "否",
                # 飞书记录 ID，账号管理改/删使用；内部字段，不参与登录比对
                "_record_id": it.get("record_id", ""),
                "email_address": _tv(fl.get("email_address")).strip(),
                "email_auth_code": _tv(fl.get("email_auth_code")).strip(),
                "market": _tv(fl.get("负责市场")).strip(),
            }
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
    return users

def _get_users(force_refresh=False):
    """获取账号字典：优先飞书表（60秒缓存），飞书失败时回退硬编码 USERS。
    force_refresh=True 时跳过缓存强制拉取（登录失败重试场景使用）。"""
    now = time.time()
    if not force_refresh and _users_cache["data"] is not None \
            and now - _users_cache["ts"] < _ACCOUNT_CACHE_TTL:
        return _users_cache["data"]
    try:
        users = _fetch_users_from_feishu()
        _users_cache["data"] = users
        _users_cache["ts"] = now
        return users
    except Exception as e:
        # 兜底：飞书故障（网络/凭证/限流）时回退硬编码账号，保证系统不被锁死
        print(f"[auth] 警告: 读取飞书账号表失败，回退到内置兜底账号: {e}")
        if _users_cache["data"] is not None:
            # 有旧缓存则沿用旧数据（可能略有延迟，但不影响登录可用性）
            return _users_cache["data"]
        return USERS

def _warmup_account_table():
    """启动后台预热：尽早建表/写种子，失败不影响服务启动（登录时仍会自动重试/回退）。"""
    try:
        _get_users(force_refresh=True)
        if _users_cache["data"] is not None:
            print("[auth] 飞书账号表初始化完成")
        else:
            print("[auth] 飞书账号表暂不可用，当前使用内置兜底账号（登录时会自动重试）")
    except Exception as e:
        print(f"[auth] 飞书账号表初始化失败（登录时将自动重试/回退兜底账号）: {e}")

def _account_rows(users):
    return [
        {
            "username": name,
            "name": info.get("name") or "",
            "role": info.get("role") or "",
            "market": info.get("market") or "",
            "enabled": info.get("enabled", True),
        }
        for name, info in (users or {}).items()
    ]


def _request_fields_set(model):
    fields = getattr(model, "model_fields_set", None)
    if fields is None:
        fields = getattr(model, "__fields_set__", set())
    return fields


def _invalidate_users_cache():
    """写操作成功后调用：立即失效账号缓存并强制刷新，保证改完马上生效。
    刷新失败则置空缓存（下次读取会重新拉取；拉取失败仍回退兜底 USERS）。"""
    _users_cache["data"] = None
    _users_cache["ts"] = 0.0
    try:
        _get_users(force_refresh=True)
    except Exception as e:
        print(f"[admin] 账号缓存刷新失败，下次读取将重试: {e}")

def _find_user_by_record_id(record_id):
    """按飞书 record_id 找到对应账号：返回 (username, user_dict) 或 (None, None)。
    管理写操作专用：强制拉取最新数据，避免 60 秒缓存内拿到旧记录。"""
    users = _get_users(force_refresh=True)
    for uname, u in users.items():
        if u.get("_record_id") == record_id:
            return uname, u
    return None, None

def _count_active_sysadmins(users):
    """统计启用中的系统管理员数量（最后一个系统管理员不能被改掉）。"""
    return sum(1 for u in users.values()
               if u.get("role") == "sysadmin" and u.get("enabled", True))

# ============================================================
# 账号管理 API（配置中心「账号管理」页）
# 列表：系统管理员与管理员。增/改/删：仅系统管理员。
# 数据源：飞书多维表「系统账号」表；写操作成功后立即失效账号缓存。
# ============================================================
class AdminAccountCreate(BaseModel):
    username: str = ""
    password: str = ""
    name: str = ""
    role: str = "sales"
    market: Optional[Any] = None

class AdminAccountUpdate(BaseModel):
    name: Optional[str] = None
    role: Optional[str] = None
    password: Optional[str] = None
    enabled: Optional[bool] = None
    market: Optional[Any] = None

@app.get("/api/admin/accounts")
async def api_admin_accounts_list(request: Request):
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    denied = _require_role(user_info, MANAGER_ROLES, "仅管理员可查看账号")
    if denied:
        return denied
    try:
        users = _get_users(force_refresh=True)
    except Exception as e:
        print(f"[admin] 读取账号列表失败: {e}")
        return JSONResponse({"ok": False, "message": f"读取账号列表失败：{e}"}, status_code=502)
    items = []
    for uname, u in users.items():
        items.append({
            "username": uname,
            "name": u.get("name", uname),
            "role": u.get("role", "sales"),
            "enabled": u.get("enabled", True),
            "record_id": u.get("_record_id", ""),
            "market": u.get("market") or "",
        })
    from app.account_market import sort_accounts
    items = sort_accounts(items)
    return {"ok": True, "items": items, "total": len(items)}

@app.post("/api/admin/accounts")
async def api_admin_account_create(req: AdminAccountCreate, request: Request):
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    denied = _require_role(user_info, ("sysadmin",), "仅系统管理员可新增账号")
    if denied:
        return denied

    username = (req.username or "").strip()
    password = req.password or ""
    name = (req.name or "").strip() or username
    role = (req.role or "").strip()
    if not username:
        return JSONResponse({"ok": False, "message": "用户名不能为空"}, status_code=400)
    if len(password) < 6:
        return JSONResponse({"ok": False, "message": "密码至少 6 位"}, status_code=400)
    if role not in ACCOUNT_ROLES:
        return JSONResponse({"ok": False, "message": "角色仅支持 sysadmin / admin / sales"}, status_code=400)

    try:
        users = _get_users(force_refresh=True)
        if username in users:
            return JSONResponse({"ok": False, "message": f"用户名「{username}」已存在，请更换"}, status_code=400)
        from app.account_market import plan_account_create
        create_changes = {}
        if "market" in _request_fields_set(req):
            create_changes["market"] = req.market
        decision = plan_account_create(_account_rows(users), username, role, create_changes)
        if not decision["ok"]:
            return JSONResponse({"ok": False, "message": decision["message"]}, status_code=400)
        tid = _ensure_account_table()
        fields = {"用户名": username, "密码": password, "姓名": name,
                  "角色": role, "启用": "是", "负责市场": decision["market"]}
        resp = _feishu_api(
            "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
            {"fields": fields})
        rec = resp.get("data", {}).get("record", {})
        _invalidate_users_cache()
        return {"ok": True, "message": "账号已创建",
                "record_id": rec.get("record_id", ""),
                "account": {"username": username, "name": name,
                            "role": role, "enabled": True,
                            "market": decision["market"],
                            "record_id": rec.get("record_id", "")}}
    except Exception as e:
        print(f"[admin] 新增账号失败（{username}）: {e}")
        return JSONResponse({"ok": False, "message": f"新增账号失败：{e}"}, status_code=502)

@app.put("/api/admin/accounts/{record_id}")
async def api_admin_account_update(record_id: str, req: AdminAccountUpdate, request: Request):
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    from app.account_market import market_edit_guard
    actor = canonical_role(user_info.get("role"))
    guard = market_edit_guard(actor, _request_fields_set(req))
    if not guard["ok"]:
        status = 400 if actor in MANAGER_ROLES else 403
        return JSONResponse({"ok": False, "message": guard["message"]}, status_code=status)

    try:
        target_uname, target_user = _find_user_by_record_id(record_id)
        if not target_user:
            return JSONResponse({"ok": False, "message": "账号不存在或已被删除"}, status_code=404)

        fields = {}
        if req.name is not None:
            name = req.name.strip() or target_uname
            fields["姓名"] = name
        if req.role is not None:
            role = req.role.strip()
            if role not in ACCOUNT_ROLES:
                return JSONResponse({"ok": False, "message": "角色仅支持 sysadmin / admin / sales"}, status_code=400)
            fields["角色"] = role
        if req.password is not None and req.password != "":
            # 空字符串/不传 = 不修改密码
            if len(req.password) < 6:
                return JSONResponse({"ok": False, "message": "密码至少 6 位"}, status_code=400)
            fields["密码"] = req.password
        if req.enabled is not None:
            fields["启用"] = "是" if req.enabled else "否"

        # ---- 防呆规则 ----
        is_self = (target_uname == user_info.get("username"))
        if is_self and fields.get("启用") == "否":
            return JSONResponse({"ok": False, "message": "不能停用当前登录账号"}, status_code=400)
        if is_self and "角色" in fields:
            return JSONResponse({"ok": False, "message": "不能修改当前登录账号的角色（如需变更请由其他管理员操作）"}, status_code=400)
        # 预演变更后的状态：不能让系统失去最后一个启用中的 admin
        new_role = fields.get("角色", target_user.get("role"))
        new_enabled = fields.get("启用")
        new_enabled = True if new_enabled == "是" else (False if new_enabled == "否" else target_user.get("enabled", True))
        users_now = _get_users(force_refresh=True)
        if new_role != "sysadmin" or not new_enabled:
            # 取最新全量账号模拟变更后统计
            remain = 0
            for uname, u in users_now.items():
                r = new_role if uname == target_uname else u.get("role")
                en = new_enabled if uname == target_uname else u.get("enabled", True)
                if r == "sysadmin" and en:
                    remain += 1
            if remain < 1:
                return JSONResponse({"ok": False, "message": "系统至少需保留一个启用中的系统管理员账号"}, status_code=400)

        from app.account_market import plan_account_update
        update_changes = {}
        if req.name is not None:
            update_changes["name"] = fields.get("姓名", req.name)
        if req.role is not None:
            update_changes["role"] = fields.get("角色", req.role)
        if req.enabled is not None:
            update_changes["enabled"] = req.enabled
        if "market" in _request_fields_set(req):
            update_changes["market"] = req.market
        current = users_now.get(target_uname) or target_user
        decision = plan_account_update(
            {
                "username": target_uname,
                "role": current.get("role"),
                "market": current.get("market") or "",
            },
            _account_rows(users_now),
            update_changes,
            actor)
        if not decision["ok"]:
            return JSONResponse({"ok": False, "message": decision["message"]}, status_code=400)
        for key, value in decision["fields"].items():
            if key in ("姓名", "角色", "启用"):
                continue
            fields[key] = value

        if not fields:
            return {"ok": True, "message": "无需要修改的内容"}
        _feishu_api(
            "PUT",
            f"/bitable/v1/apps/{FEISHU_ATK}/tables/{_account_table_id}/records/{record_id}",
            {"fields": fields})
        _invalidate_users_cache()
        from app.operation_log import account_operation_entries
        for action_name, summary in account_operation_entries(
                current.get("market") or "",
                current.get("enabled", True),
                fields,
                req.enabled):
            _record_operation(user_info, action_name, target_uname, summary)
        return {"ok": True, "message": "账号已更新"}
    except Exception as e:
        print(f"[admin] 修改账号失败（{record_id}）: {e}")
        return JSONResponse({"ok": False, "message": f"修改账号失败：{e}"}, status_code=502)

@app.delete("/api/admin/accounts/{record_id}")
async def api_admin_account_delete(record_id: str, request: Request):
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    denied = _require_role(user_info, ("sysadmin",), "仅系统管理员可删除账号")
    if denied:
        return denied

    try:
        target_uname, target_user = _find_user_by_record_id(record_id)
        if not target_user:
            return JSONResponse({"ok": False, "message": "账号不存在或已被删除"}, status_code=404)
        if target_uname == user_info.get("username"):
            return JSONResponse({"ok": False, "message": "不能删除当前登录账号"}, status_code=400)
        # 不能删除最后一个启用中的系统管理员
        if target_user.get("role") == "sysadmin" and target_user.get("enabled", True) \
                and _count_active_sysadmins(_get_users(force_refresh=True)) <= 1:
            return JSONResponse({"ok": False, "message": "系统至少需保留一个启用中的系统管理员账号"}, status_code=400)
        _feishu_api(
            "DELETE",
            f"/bitable/v1/apps/{FEISHU_ATK}/tables/{_account_table_id}/records/{record_id}")
        _invalidate_users_cache()
        return {"ok": True, "message": f"账号「{target_uname}」已删除"}
    except Exception as e:
        print(f"[admin] 删除账号失败（{record_id}）: {e}")
        return JSONResponse({"ok": False, "message": f"删除账号失败：{e}"}, status_code=502)

# ============================================================
# 商机线索表（飞书多维表格「商机线索」）
# 销售从商机信号认领的线索落库锁定归属，可补录公司/邮箱/备注、
# 转客户或释放；邮件助手直接引用跟进中线索作为收件客户。
# 表结构不存在时自动建表；启动时后台预热（同系统账号表模式）。
# ============================================================
# 线索读写都走 _ensure_leads_table()。配了 FEISHU_LEADS_TABLE_ID 就用这张表，不再按名字找、也不新建。
# 没配时才按 FEISHU_LEADS_TABLE_NAME（默认「商机线索」）查找。
LEADS_TABLE_NAME = os.getenv("FEISHU_LEADS_TABLE_NAME", "商机线索")
LEADS_TABLE_ID = os.getenv("FEISHU_LEADS_TABLE_ID", "").strip()
REGION_CONFIDENCE_OPTIONS = ("高", "中", "低", "无", "人工确认")
LEADS_FIELD_MAP = {
    "标题": "线索标题",
    "商机类型": "商机类型",
    "公司机构": "公司/机构",
    "摘要": "摘要",
    "来源": "来源",
    "搜索来源": "搜索来源",
    "地区": "地区",
    "发布日期": "发布日期",
    "认领人": "认领人",
    "认领时间": "认领时间",
    "状态": "状态",
    "联系邮箱": "联系邮箱",
    "跟进备注": "跟进备注",
    "邮箱来源": "邮箱来源",
    "认领状态": "认领状态",
    "综合评分": "综合评分",
    "评级": "评级",
    "官网": "官网",
    "行业": "行业",
    "邮箱格式": "邮箱格式",
    "决策人": "决策人",
    "LinkedIn": "LinkedIn",
    "电话": "电话",
    "进口记录": "进口记录",
    "补搜状态": "补搜状态",
    "跟进状态": "跟进状态",
    "发件邮箱": "发件邮箱",
    "最近发信时间": "最近发信时间",
    "发信次数": "发信次数",
    "入池时间": "入池时间",
    "页面类型": "页面类型",
    "买家类型": "买家类型",
    "系统排除": "系统排除",
    "市场优先级": "市场优先级",
    "观察标签": "观察标签",
    "判型结果": "判型结果",
    "判型角色": "判型角色",
    "判型证据": "判型证据",
    "反馈结果": "反馈结果",
    "反馈原因": "反馈原因",
    "反馈时间": "反馈时间",
    "审核状态": "审核状态",
    "审核动作": "审核动作",
    "审核人": "审核人",
    "审核时间": "审核时间",
    "反馈销售": "反馈销售",
    "驳回原因": "驳回原因",
    "地区对照": "地区对照",
    "地区置信": "地区置信",
    "人工确认时间": "人工确认时间",
    "确认人": "确认人",
    "导入人": "导入人",
    "导入归属": "导入归属",
}
LEAD_ACTIVE_STATUS = ("跟进中", "已转客户")
LEAD_STATUS_OPTIONS = ("跟进中", "已转客户", "已释放")
LEAD_OPP_OPTIONS = ("诊所扩张", "招标采购", "展会机会", "渠道动态", "采购动态")
# 线索开发信跟进状态（单选）。六档由发信、回信和时间衰减自动转移。
# 旧选项保留，存量值仍合法；「开发信已发」在列表时改写成「已发开发信」。
# 四个阈值先集中在常量，后续再接到配置中心。
FOLLOW_HOURS_UNANSWERED_REPLY = 24
FOLLOW_DAYS_NUDGE = 25
FOLLOW_DAYS_NO_MAIL = 90
FOLLOW_DAYS_REDEV_NO_REPLY = 15
LEAD_FOLLOW_STATUS_OPTIONS = (
    "待开发", "已发开发信", "客户已回信", "持续跟进中", "已搁置", "再开发中",
    "开发信已发", "客户已回", "洽谈中", "已成交",
)
FOLLOW_STATUS_RENAME = {"开发信已发": "已发开发信"}
FOLLOW_FEEDBACK_RESULTS = ("有效", "无效", "存疑")

_leads_table_id = None
_leads_cache = {"data": None, "ts": 0.0}
_leads_fetch_lock = threading.Lock()
_LEADS_CACHE_TTL = 30  # 线索列表内存缓存秒数。三个列表接口共用；写成功后必须失效。


def _ensure_leads_table():
    """返回商机线索表的 table_id。

    FEISHU_LEADS_TABLE_ID 有值时直接用这张表，不新建。
    没配时按 FEISHU_LEADS_TABLE_NAME（默认「商机线索」）查找，没有才创建。
    """
    global _leads_table_id
    if _leads_table_id:
        return _leads_table_id
    if not FEISHU_ATK:
        raise RuntimeError("FEISHU_APP_TOKEN 未配置")
    if LEADS_TABLE_ID:
        _leads_table_id = LEADS_TABLE_ID
        _ensure_leads_fields(_leads_table_id)
        return _leads_table_id
    resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables?page_size=100")
    for t in resp.get("data", {}).get("items", []):
        if t.get("name") == LEADS_TABLE_NAME:
            _leads_table_id = t.get("table_id")
            # 旧表幂等补字段（如「邮箱来源」），内部吞异常不阻断
            _ensure_leads_fields(_leads_table_id)
            return _leads_table_id
    fields = [
        {"field_name": "线索标题", "type": 1},   # 文本（主字段）
        {"field_name": "商机类型", "type": 3,    # 单选
         "property": {"options": [{"name": n} for n in LEAD_OPP_OPTIONS]}},
        {"field_name": "公司/机构", "type": 1},  # 文本
        {"field_name": "摘要", "type": 1},       # 文本
        {"field_name": "来源", "type": 1},       # 文本
        {"field_name": "搜索来源", "type": 1},   # 文本
        {"field_name": "地区", "type": 1},       # 文本
        {"field_name": "发布日期", "type": 1},   # 文本
        {"field_name": "认领人", "type": 1},     # 文本
        {"field_name": "认领时间", "type": 1},   # 文本（ISO 时间）
        {"field_name": "状态", "type": 3,        # 单选
         "property": {"options": [{"name": n} for n in LEAD_STATUS_OPTIONS]}},
        {"field_name": "联系邮箱", "type": 1},   # 文本
        {"field_name": "跟进备注", "type": 1},   # 文本
        {"field_name": "邮箱来源", "type": 1},   # 文本（智能查找采用邮箱时记录来源 URL）
        {"field_name": "认领状态", "type": 3,    # 单选：未认领/已认领
         "property": {"options": [{"name": "未认领"}, {"name": "已认领"}]}},
        {"field_name": "综合评分", "type": 2},   # 数字（0-100）
        {"field_name": "评级", "type": 1},       # 文本：A/B/C，严格按 _grade_from_score(综合评分) 同源回写
        {"field_name": "官网", "type": 1},       # 文本
        {"field_name": "行业", "type": 1},       # 文本
        {"field_name": "邮箱格式", "type": 1},   # 文本
        {"field_name": "决策人", "type": 1},     # 文本
        {"field_name": "LinkedIn", "type": 1},   # 文本
        {"field_name": "电话", "type": 1},         # 文本：官网联系页提取的电话（含可拨 WhatsApp 的号码），不做格式校验
        {"field_name": "进口记录", "type": 1},   # 文本
        {"field_name": "补搜状态", "type": 3,    # 单选
         "property": {"options": [
             {"name": "未补搜"}, {"name": "轻补搜中"},
             {"name": "已轻补"}, {"name": "深度补搜中"},
             {"name": "已深度补全"}, {"name": "补搜失败"},
             {"name": "已检索·未找到联系方式"}, {"name": "需人工补全·官网反爬"}
         ]}},
        {"field_name": "跟进状态", "type": 3,    # 单选（开发信跟进）
         "property": {"options": [{"name": n} for n in LEAD_FOLLOW_STATUS_OPTIONS]}},
        {"field_name": "发件邮箱", "type": 1},   # 文本（实际发件销售邮箱）
        {"field_name": "最近发信时间", "type": 1},  # 文本
        {"field_name": "发信次数", "type": 2},   # 数字
        {"field_name": "入池时间", "type": 1},   # 文本（ISO 时间，线索进入公海池的时间戳）
        {"field_name": "地区置信", "type": 3,
         "property": {"options": [{"name": n} for n in REGION_CONFIDENCE_OPTIONS]}},
        {"field_name": "反馈结果", "type": 1},
        {"field_name": "反馈原因", "type": 1},
        {"field_name": "反馈时间", "type": 1},
        {"field_name": "审核状态", "type": 1},
        {"field_name": "审核动作", "type": 1},
        {"field_name": "审核人", "type": 1},
        {"field_name": "审核时间", "type": 1},
        {"field_name": "反馈销售", "type": 1},
        {"field_name": "驳回原因", "type": 1},
        {"field_name": "地区对照", "type": 1},
        {"field_name": "人工确认时间", "type": 1},
        {"field_name": "确认人", "type": 1},
        {"field_name": "导入人", "type": 1},
        {"field_name": "导入归属", "type": 1},
        {"field_name": "自定义标签", "type": 1},
    ]
    resp = _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables",
                       {"table": {"name": LEADS_TABLE_NAME,
                                  "default_view_name": "线索列表",
                                  "fields": fields}})
    _leads_table_id = resp.get("data", {}).get("table_id")
    if not _leads_table_id:
        raise RuntimeError(f"创建「{LEADS_TABLE_NAME}」表失败: {resp}")
    print(f"[leads] 已创建飞书线索表「{LEADS_TABLE_NAME}」: {_leads_table_id}")
    return _leads_table_id


# 线索表全量字段定义（表名 -> 类型/选项）。用于对线上旧表做幂等补字段：
# 线上表由旧版代码建好时可能缺少后加的字段（如「邮箱来源」），预热/写操作时自动补齐。
LEADS_FIELDS_SCHEMA = [
    {"field_name": "线索标题", "type": 1},
    {"field_name": "商机类型", "type": 3,
     "property": {"options": [{"name": n} for n in LEAD_OPP_OPTIONS]}},
    {"field_name": "公司/机构", "type": 1},
    {"field_name": "摘要", "type": 1},
    {"field_name": "来源", "type": 1},
    {"field_name": "搜索来源", "type": 1},
    {"field_name": "地区", "type": 1},
    {"field_name": "发布日期", "type": 1},
    {"field_name": "认领人", "type": 1},
    {"field_name": "认领时间", "type": 1},
    {"field_name": "状态", "type": 3,
     "property": {"options": [{"name": n} for n in LEAD_STATUS_OPTIONS]}},
    {"field_name": "联系邮箱", "type": 1},
    {"field_name": "跟进备注", "type": 1},
    {"field_name": "邮箱来源", "type": 1},
    {"field_name": "认领状态", "type": 3,
     "property": {"options": [{"name": "未认领"}, {"name": "已认领"}]}},
    {"field_name": "综合评分", "type": 2},
    {"field_name": "评级", "type": 1},
    {"field_name": "官网", "type": 1},
    {"field_name": "行业", "type": 1},
    {"field_name": "邮箱格式", "type": 1},
    {"field_name": "决策人", "type": 1},
    {"field_name": "LinkedIn", "type": 1},
    {"field_name": "电话", "type": 1},
    {"field_name": "进口记录", "type": 1},
    {"field_name": "补搜状态", "type": 3,
     "property": {"options": [
         {"name": "未补搜"}, {"name": "轻补搜中"},
         {"name": "已轻补"}, {"name": "深度补搜中"},
         {"name": "已深度补全"}, {"name": "补搜失败"},
         {"name": "已检索·未找到联系方式"}, {"name": "需人工补全·官网反爬"}
     ]}},
    {"field_name": "跟进状态", "type": 3,
     "property": {"options": [{"name": n} for n in LEAD_FOLLOW_STATUS_OPTIONS]}},
    {"field_name": "发件邮箱", "type": 1},
    {"field_name": "最近发信时间", "type": 1},
    {"field_name": "发信次数", "type": 2},
    {"field_name": "入池时间", "type": 1},
    {"field_name": "地区置信", "type": 3,
     "property": {"options": [{"name": n} for n in REGION_CONFIDENCE_OPTIONS]}},
    {"field_name": "页面类型", "type": 1},   # 文本：company/directory/b2b_platform/news_report/navigation/competitor/unknown
    {"field_name": "买家类型", "type": 1},   # 文本：importer/distributor/wholesaler/dealer/hospital/clinic/manufacturer/unknown（用文本避免单选枚举置空）
    {"field_name": "系统排除", "type": 1},   # 文本：AI/规则判定非买家时写排除原因（如 ai:not_company），公海池过滤；留空=正常。只标记不删除，可回滚
    {"field_name": "质量标记", "type": 1},   # 文本：一档规则直接定性跳过Coze时写 rule_finalized，便于误杀申诉回溯；空=经Coze或未落规则判定
    {"field_name": "市场优先级", "type": 3,
     "property": {"options": [{"name": n} for n in ("P0", "P1", "P2", "待识别")]}},
    {"field_name": "观察标签", "type": 1},   # 文本：human_medical_mixed 等，标注需观察但不立即排除的线索
    {"field_name": "反馈结果", "type": 1},   # 文本：有效/无效/存疑
    {"field_name": "反馈原因", "type": 1},   # 文本，可空
    {"field_name": "反馈时间", "type": 1},
    {"field_name": "审核状态", "type": 1},   # 文本：已审核；空=未审核
    {"field_name": "审核动作", "type": 1},   # 文本：确认/改有效/驳回原因
    {"field_name": "审核人", "type": 1},
    {"field_name": "审核时间", "type": 1},
    {"field_name": "反馈销售", "type": 1},   # 文本：提交无效/存疑的销售
    {"field_name": "驳回原因", "type": 1},   # 文本：审核侧驳回说明，认领时清空
    {"field_name": "地区对照", "type": 1},   # 文本：审核所选国家 vs 系统原判地区
    {"field_name": "人工确认时间", "type": 1},  # 文本：补判地区确认时间
    {"field_name": "确认人", "type": 1},     # 文本：补判地区确认人
    {"field_name": "导入人", "type": 1},
    {"field_name": "导入归属", "type": 1},
    {"field_name": "自定义标签", "type": 1},   # 文本：导入自由标签，键:值；键:值 格式拼接
]


def _canon_follow(status) -> str:
    text = str(status or "").strip() or "待开发"
    return FOLLOW_STATUS_RENAME.get(text, text)


def _parse_follow_time(value):
    text = str(value or "").strip().replace("T", " ")
    if not text:
        return None
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(text[:n], fmt).replace(
                tzinfo=timezone(timedelta(hours=8)))
        except Exception:
            continue
    return None


def _status_on_send(current) -> str:
    """发信确认后的下一状态。单向再发不升级。"""
    status = _canon_follow(current)
    if status == "待开发":
        return "已发开发信"
    if status == "客户已回信":
        return "持续跟进中"
    if status == "已搁置":
        return "再开发中"
    return status


def _status_on_reply(current) -> str:
    """关联到线索的回信。客户自己回来时，搁置直接回热。"""
    status = _canon_follow(current)
    if status == "已发开发信":
        return "客户已回信"
    if status in ("再开发中", "已搁置"):
        return "持续跟进中"
    return status


def _followup_thresholds() -> dict:
    """读系统配置。读失败时用常量默认值。"""
    defaults = {
        "followup_reply_hours": FOLLOW_HOURS_UNANSWERED_REPLY,
        "followup_nudge_days": FOLLOW_DAYS_NUDGE,
        "followup_idle_days": FOLLOW_DAYS_NO_MAIL,
        "followup_redormant_days": FOLLOW_DAYS_REDEV_NO_REPLY,
    }
    try:
        from app import business
        loaded = business.get_followup_settings()
    except Exception as e:
        print(f"[follow] 读取跟进规则失败，使用默认值: {e}")
        return defaults
    for key, default in defaults.items():
        value = loaded.get(key)
        if not isinstance(value, (int, float)) or value <= 0:
            loaded[key] = default
    return loaded


def _decay_follow_status(status, last_any, last_reply, last_sent, now,
                         idle_days=None, redormant_days=None) -> str:
    idle_days = idle_days if isinstance(idle_days, (int, float)) and idle_days > 0 else FOLLOW_DAYS_NO_MAIL
    redormant_days = (redormant_days if isinstance(redormant_days, (int, float)) and redormant_days > 0
                      else FOLLOW_DAYS_REDEV_NO_REPLY)
    status = _canon_follow(status)
    if status == "已搁置":
        return status
    if status == "再开发中":
        replied_after = bool(last_reply and last_sent and last_reply >= last_sent)
        if (not replied_after and last_sent
                and (now - last_sent) >= timedelta(days=redormant_days)):
            return "已搁置"
    if last_any and (now - last_any) >= timedelta(days=idle_days):
        return "已搁置"
    return status


def _lead_inbound_times() -> dict:
    """关联线索的收件时间。读不到邮件表时返回空，不改状态。"""
    inbound = {}
    try:
        from app import business
        rows = business.fetch_mails(force_refresh=True, create_if_missing=False)
    except Exception as e:
        print(f"[follow] 读取邮件记录失败，跳过时间判定: {e}")
        return inbound
    for row in rows or []:
        rid = str(row.get("lead_id") or "").strip()
        if not rid or str(row.get("direction") or "").strip() != "收件":
            continue
        ts = _parse_follow_time(row.get("time"))
        if not ts:
            continue
        prev = inbound.get(rid)
        if not prev or ts > prev:
            inbound[rid] = ts
    return inbound


def apply_lead_reply(record_id: str) -> str:
    """回信事件。sync_inbox 关联到线索后调用；测试可在写入邮件记录后直接调用。"""
    fields = _load_lead_fields(record_id)
    if fields is None:
        return ""
    current = str(_tv(fields.get("跟进状态")) or "").strip()
    nxt = _status_on_reply(current)
    if nxt != current:
        _update_leads_record(record_id, {"跟进状态": nxt})
    return nxt


def _apply_follow_decay(leads):
    """列表惰性判定：改名、回信转移、时间衰减，并附上最近回信时间供前端标红。"""
    if not leads:
        return leads
    inbound = _lead_inbound_times()
    now = datetime.now(timezone(timedelta(hours=8)))
    thresholds = _followup_thresholds()
    idle_days = thresholds["followup_idle_days"]
    redormant_days = thresholds["followup_redormant_days"]
    for ld in leads:
        rid = str(ld.get("record_id") or "").strip()
        original = str(ld.get("跟进状态") or "").strip()
        status = _canon_follow(original or "待开发")
        last_sent = _parse_follow_time(ld.get("最近发信时间"))
        last_reply = inbound.get(rid) if rid else None
        last_any = last_sent
        if last_reply and (not last_any or last_reply > last_any):
            last_any = last_reply
        if last_reply and (not last_sent or last_reply >= last_sent):
            status = _status_on_reply(status)
        status = _decay_follow_status(
            status, last_any, last_reply, last_sent, now, idle_days, redormant_days)
        shown = status
        should_write = bool(rid and status != original and not (original == "" and status == "待开发"))
        if should_write:
            if _update_leads_record(rid, {"跟进状态": status}):
                shown = status
            else:
                shown = original or "待开发"
        ld["跟进状态"] = shown or "待开发"
        ld["最近回信时间"] = last_reply.strftime("%Y-%m-%d %H:%M") if last_reply else ""
    return leads


# 非真实买家的 AI 分类结果：命中即系统排除（移出公海池，仅标记不删除）
_EXCLUDE_PAGE_TYPES = ("directory", "b2b_platform", "news_report", "navigation", "competitor")


def _ai_exclude_reason(page_type: str, buyer_type: str) -> str:
    """根据 AI 分类返回系统排除原因；属于真实买家返回空串。
    搜索写库已改用 _local_exclude_reason，本函数不再参与主流程。"""
    pt = (page_type or "").strip().lower()
    bt = (buyer_type or "").strip().lower()
    if pt in _EXCLUDE_PAGE_TYPES:
        return f"ai:{pt}"
    # 制造商/工厂是同行卖家而非采购方（company 页但 buyer_type=manufacturer 也排除）
    if bt == "manufacturer":
        return "ai:manufacturer"
    return ""


def _local_exclude_reason(lead: dict) -> str:
    """本地排除规则。空串表示不排除，线索正常入库。
    判型角色是平台与目录站、中国厂商海外站、非目标站点、重复记录时触发系统排除。
    判型结果是「不相关」但角色不是这几类的，不在这几条里，返回空串。"""
    title = ""
    for key in ("线索标题", "标题", "company_name", "page_title", "title"):
        value = str((lead or {}).get(key) or "").strip()
        if value:
            title = value
            break
    if not title or len(title) < 3:
        return "rule:invalid_title"
    website = ""
    for key in ("官网", "website", "搜索来源", "url"):
        value = str((lead or {}).get(key) or "").strip()
        if value:
            website = value
            break
    if not website:
        return "rule:no_website"
    role = str((lead or {}).get("判型角色") or (lead or {}).get("role") or "").strip()
    # 角色识别走判型角色表合成（角色标识是稳定键）：表里改角色名后排除仍生效；
    # 兜底名命中保证改名过渡期的历史角色名不受影响。
    if _judge_role_is("platform_directory", role):
        return "rule:directory"
    if _judge_role_is("china_overseas", role):
        return "rule:manufacturer"
    if role == "非目标站点":
        return "rule:non_target"
    if role == "重复记录":
        return "rule:duplicate"
    return ""


def _apply_judge_role_exclusion(record_id: str, website: str, role: str):
    """判型回写后补角色两条。标题和官网已在搜索写库时查过，这里只在命中角色时写入。"""
    reason = _local_exclude_reason({
        "线索标题": "已入库",
        "官网": website or "https://kept.local",
        "判型角色": role,
    })
    if reason in ("rule:directory", "rule:manufacturer", "rule:non_target", "rule:duplicate"):
        _update_leads_record(record_id, {"系统排除": reason})


def _ensure_leads_fields(tid):
    """幂等补齐线索表缺失字段（含单选选项）。线上旧表没有「邮箱来源」等新字段时自动补上。"""
    try:
        resp = _feishu_api(
            "GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields?page_size=100")
        existing = {}
        for f in resp.get("data", {}).get("items", []):
            existing[f.get("field_name", "")] = f
        for fdef in LEADS_FIELDS_SCHEMA:
            name = fdef["field_name"]
            cur = existing.get(name)
            if not cur:
                # 主字段（线索标题）是建表时自动生成的，正常不会缺失；缺失时尝试创建
                _feishu_api(
                    "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields",
                    fdef)
                print(f"[leads] 线索表补字段「{name}」")
                continue
            # 单选字段：选项不全则补齐（PUT 更新字段 property）
            if fdef.get("type") == 3 and fdef.get("property", {}).get("options"):
                want = {o["name"] for o in fdef["property"]["options"]}
                have = {o.get("name", "") for o in
                        (cur.get("property") or {}).get("options", [])}
                missing = want - have
                if missing:
                    merged = list((cur.get("property") or {}).get("options", [])) + \
                             [{"name": n} for n in sorted(missing)]
                    _feishu_api(
                        "PUT",
                        f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields/{cur.get('field_id')}",
                        {"field_name": name, "type": 3,
                         "property": {"options": merged}})
                    print(f"[leads] 线索表单选字段「{name}」补选项：{sorted(missing)}")
    except Exception as e:
        # 字段补齐失败不阻断主流程（读接口通常不依赖新字段；写新字段时若仍缺失会另行报错）
        print(f"[leads] 线索表字段补齐检查失败（忽略）: {e}")


def _warmup_leads_table():
    """启动后台预热：尽早建表并读取一次，失败不影响服务启动（接口调用时会重试）。"""
    try:
        _fetch_leads(force_refresh=True)
        print(f"[leads] 飞书线索表初始化完成（{len(_leads_cache['data'] or [])} 条）")
    except Exception as e:
        print(f"[leads] 飞书线索表初始化失败（接口调用时将自动重试）: {e}")


_legacy_score_migrated = False


async def _migrate_legacy_scores():
    """已停用。启动时不再调用，函数内也不再跑 Coze 打分。"""
    return
    global _legacy_score_migrated
    if _legacy_score_migrated:
        return
    _legacy_score_migrated = True
    await asyncio.sleep(20)  # 等飞书表预热完成，避免与启动建表争抢
    try:
        leads = _fetch_leads(force_refresh=True)
    except Exception as e:
        print(f"[score-migrate] 读取线索失败，跳过本次迁移: {e}")
        return
    fixed = 0
    for ld in leads:
        rid = ld.get("record_id", "")
        if not rid or _lead_is_reachable(ld):
            continue
        try:
            old = int(float(ld.get("综合评分") or 0))
        except (TypeError, ValueError):
            continue
        if old < 50:
            continue  # 已是低分，无需修正
        try:
            new_score, page_type, buyer_type = await call_coze_scoring_workflow(ld)
            upd = {"综合评分": new_score, "评级": _grade_from_score(new_score)}
            if page_type:
                upd["页面类型"] = page_type
            if buyer_type:
                upd["买家类型"] = buyer_type
            if new_score != old or page_type or buyer_type:
                _update_leads_record(rid, upd)
                if new_score != old:
                    fixed += 1
                print(f"[score-migrate] 校正虚高分：{ld.get('公司/机构','')} {old} -> {new_score}（{page_type}/{buyer_type}）")
            await asyncio.sleep(0.3)
        except Exception as e:
            print(f"[score-migrate] 单条校正失败（{rid}）: {e}")
    if fixed:
        _invalidate_leads_cache()
    print(f"[score-migrate] 历史评分迁移完成，共校正 {fixed} 条不可触达线索")


async def _reset_stuck_enrichment():
    """启动时复位因部署/重启被杀掉的在途补搜任务。
    线上线程在 轻补搜中/深度补搜中 被中断后，状态会永久滞留导致前端转圈。
    重启即代表没有任何在途任务，故把滞留的"补搜中"统一复位为"未补搜"，允许重试。幂等。"""
    await asyncio.sleep(15)  # 等飞书表预热完成
    try:
        leads = _fetch_leads(force_refresh=True)
    except Exception as e:
        print(f"[enrich-reset] 读取线索失败，跳过复位: {e}")
        return
    stuck_states = {"轻补搜中", "深度补搜中"}
    reset = 0
    for ld in leads:
        rid = ld.get("record_id", "")
        status = (str(ld.get("补搜状态") or "")).strip()
        if not rid or status not in stuck_states:
            continue
        try:
            _update_leads_record(rid, {"补搜状态": "未补搜"})
            reset += 1
            print(f"[enrich-reset] 复位卡死补全：{ld.get('公司/机构','')}（{status} -> 未补搜）")
            await asyncio.sleep(0.2)
        except Exception as e:
            print(f"[enrich-reset] 单条复位失败（{rid}）: {e}")
    if reset:
        _invalidate_leads_cache()
    print(f"[enrich-reset] 补全状态复位完成，共复位 {reset} 条卡死线索")


def _norm_lead_record(rec: dict) -> dict:
    """飞书记录 -> 归一化字段（英文短 key 供前端使用，另附 record_id）。"""
    fl = rec.get("fields", {})
    out = {"record_id": rec.get("record_id", "")}
    for short, full in LEADS_FIELD_MAP.items():
        out[short] = _tv(fl.get(full))
    mapped_columns = set(LEADS_FIELD_MAP.values())
    for key, val in fl.items():
        if key in mapped_columns or key in out:
            continue
        if isinstance(val, str) or val is None:
            text = _tv(val).strip()
        elif isinstance(val, list) and all(
            isinstance(item, str) or (isinstance(item, dict) and "text" in item)
            for item in val
        ):
            text = _tv(val).strip()
        else:
            continue
        if text:
            out[key] = text
    # 市场优先级：优先读 bitable 字段值，否则从地区字段实时计算
    mp = out.get("市场优先级", "")
    if not mp or mp not in ("P0", "P1", "P2", "待识别"):
        out["市场优先级"] = _get_market_priority(out.get("地区", ""))
    return out


def _fetch_leads(force_refresh=False) -> list:
    """读取线索表全部记录（按认领时间倒序），30 秒内存缓存。
    飞书失败时抛出异常（由调用方决定降级或 502）。
    同时进来的列表请求只放行一轮飞书翻页，其余等这一轮写进缓存。"""
    now = time.time()
    if not force_refresh and _leads_cache["data"] is not None \
            and now - _leads_cache["ts"] < _LEADS_CACHE_TTL:
        return list(_leads_cache["data"])
    with _leads_fetch_lock:
        now = time.time()
        if not force_refresh and _leads_cache["data"] is not None \
                and now - _leads_cache["ts"] < _LEADS_CACHE_TTL:
            return list(_leads_cache["data"])
        tid = _ensure_leads_table()
        items = []
        page_token = None
        while True:
            path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=500"
            if page_token:
                path += f"&page_token={page_token}"
            resp = _feishu_api("GET", path)
            data = resp.get("data", {})
            for it in data.get("items", []):
                items.append(_norm_lead_record(it))
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
        items.sort(key=lambda x: x.get("认领时间", ""), reverse=True)
        _leads_cache["data"] = items
        _leads_cache["ts"] = time.time()
        return list(items)


def _invalidate_leads_cache():
    with _leads_fetch_lock:
        _leads_cache["data"] = None
        _leads_cache["ts"] = 0.0
    _invalidate_table_leads_cache()


def _find_active_lead_by_url(leads: list, url: str):
    """按搜索来源查找有效线索（状态=跟进中/已转客户），返回记录或 None。"""
    u = (url or "").strip()
    if not u:
        return None
    for ld in leads:
        if ld.get("搜索来源", "").strip() == u and ld.get("状态") in LEAD_ACTIVE_STATUS:
            return ld
    return None


class LeadClaimRequest(BaseModel):
    title: str = ""
    opp_type: str = ""
    summary: str = ""
    source: str = ""
    url: str = ""
    regions: List[str] = []
    date: str = ""
    company: Optional[str] = None
    org: Optional[str] = None


class LeadUpdateRequest(BaseModel):
    company: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    linkedin: Optional[str] = None
    status: Optional[str] = None
    note: Optional[str] = None
    email_source: Optional[str] = None
    exclusion: Optional[str] = None
    region: Optional[str] = None
    observation: Optional[str] = None
    follow_status: Optional[str] = None
    verdict: Optional[str] = None
    extra_fields: Optional[Dict[str, str]] = None


class LeadFindEmailRequest(BaseModel):
    record_id: str = ""
    company: str = ""  # 前端输入框当前值（未保存时也可直接搜索）


@app.post("/api/leads/claim")
async def api_leads_claim(req: LeadClaimRequest, request: Request):
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    title = (req.title or "").strip()
    if not title:
        return JSONResponse({"ok": False, "message": "线索标题不能为空"}, status_code=400)
    try:
        leads = _fetch_leads(force_refresh=True)
        # 按搜索来源查重：已有有效线索（跟进中/已转客户）则拒绝重复认领
        dup = _find_active_lead_by_url(leads, req.url)
        if dup:
            return JSONResponse({
                "detail": "该信号已被认领",
                "claimed_by": dup.get("认领人", ""),
                "status": dup.get("状态", ""),
            }, status_code=409)

        opp_label = (req.opp_type or "").strip()
        if opp_label not in LEAD_OPP_OPTIONS:
            # 兼容传入英文 opp_type key（clinic_expansion 等）
            from app.insights_llm import OPP_LABELS
            opp_label = OPP_LABELS.get(opp_label, "采购动态")
        # 公司/机构：优先用信号自带 AI 提取机构名（org），兼容 company 字段
        company = ((req.org or "").strip() or (req.company or "").strip())
        regions = req.regions if isinstance(req.regions, list) else []
        now_iso = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        fields = {
            "线索标题": title,
            "商机类型": opp_label,
            "公司/机构": company,
            "摘要": (req.summary or "")[:2000],
            "来源": req.source or "",
            "搜索来源": req.url or "",
            "地区": ", ".join(str(r) for r in regions if r),
            "发布日期": req.date or "",
            "认领人": user_info.get("name") or user_info.get("username", ""),
            "认领时间": now_iso,
            "状态": "跟进中",
            "联系邮箱": "",
            "跟进备注": "",
            "邮箱来源": "",
        }
        tid = _ensure_leads_table()
        resp = _feishu_api(
            "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
            {"fields": fields})
        rec = resp.get("data", {}).get("record", {})
        lead = _norm_lead_record(rec) if rec else dict(fields, record_id="")
        _invalidate_leads_cache()
        created_id = str(lead.get("record_id") or "").strip()
        if created_id:
            _start_claim_enrich(created_id)
        return {"ok": True, "lead": lead}
    except Exception as e:
        print(f"[leads] 认领失败（{title[:30]}）: {e}")
        return JSONResponse({"ok": False, "message": f"认领失败：飞书线索服务暂时不可用（{e}）"},
                            status_code=502)


@app.get("/api/leads")
async def api_leads_list(request: Request):
    token = _get_token_from_request(request)
    if not token or not _verify_token(token):
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    try:
        leads = _apply_follow_decay(_fetch_leads())
    except Exception as e:
        print(f"[leads] 读取线索列表失败: {e}")
        return JSONResponse({"ok": False, "message": f"读取线索列表失败：飞书线索服务暂时不可用（{e}）"},
                            status_code=502)
    return {"ok": True, "items": leads, "total": len(leads)}


_EXTRA_FIELD_NAME = re.compile(r"^[\u4e00-\u9fffA-Za-z0-9_ ]{1,20}$")


def _extra_field_name_error(name: str) -> str:
    if not name or len(name) > 20 or _EXTRA_FIELD_NAME.fullmatch(name) is None:
        return "字段名不合法"
    return ""


def _lead_table_field_names(tid: str) -> set:
    """读取线索表已有列名。写法对齐 _ensure_leads_fields 的字段列表请求。"""
    names = set()
    page_token = None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields?page_size=100"
        if page_token:
            path += "&page_token=" + page_token
        resp = _feishu_api("GET", path)
        if resp.get("code") != 0:
            raise RuntimeError(resp.get("msg") or resp)
        data = resp.get("data") or {}
        for item in data.get("items") or []:
            field_name = item.get("field_name") or ""
            if field_name:
                names.add(field_name)
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
        if not page_token:
            break
    return names


def _apply_extra_lead_fields(tid: str, extra: Optional[Dict[str, str]], fields: dict):
    """把自定义字段写入 fields。系统列重名返回 400；表上没有的列先建文本列。"""
    if not extra:
        return None
    cleaned = []
    for raw_name, raw_value in extra.items():
        name = str(raw_name or "").strip()
        reason = _extra_field_name_error(name)
        if reason:
            return JSONResponse({"ok": False, "message": reason}, status_code=400)
        cleaned.append((name, "" if raw_value is None else str(raw_value)))
    system_columns = set(LEADS_FIELD_MAP.values())
    existing = _lead_table_field_names(tid)
    for name, value in cleaned:
        if name in system_columns:
            return JSONResponse(
                {"ok": False, "message": "字段名与现有列『%s』冲突" % name},
                status_code=400)
        if name in existing:
            fields[name] = value
            continue
        try:
            created = _feishu_api(
                "POST",
                f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields",
                {"field_name": name, "type": 1})
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "message": "建列失败：%s" % exc},
                status_code=400)
        if created.get("code") != 0:
            return JSONResponse(
                {"ok": False, "message": "建列失败：%s" % (created.get("msg") or created)},
                status_code=400)
        existing.add(name)
        fields[name] = value
    return None


@app.put("/api/leads/{record_id}")
async def api_leads_update(record_id: str, req: LeadUpdateRequest, request: Request):
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    try:
        tid = _ensure_leads_table()
        fields = {}
        if req.company is not None:
            fields["公司/机构"] = req.company.strip()
        if req.email is not None:
            fields["联系邮箱"] = req.email.strip()
        if req.phone is not None:
            fields["电话"] = req.phone.strip()
        if req.linkedin is not None:
            fields["LinkedIn"] = req.linkedin.strip()
        if req.note is not None:
            fields["跟进备注"] = req.note.strip()
        if req.email_source is not None:
            fields["邮箱来源"] = req.email_source.strip()
        if req.status is not None:
            status = req.status.strip()
            if status not in LEAD_STATUS_OPTIONS:
                return JSONResponse({"ok": False, "message": f"状态仅支持：{'/'.join(LEAD_STATUS_OPTIONS)}"},
                                    status_code=400)
            fields["状态"] = status
        if req.exclusion is not None:
            fields["系统排除"] = req.exclusion.strip()
        if req.verdict is not None:
            verdict = req.verdict.strip()
            if verdict not in _valid_judge_verdicts():
                return JSONResponse(
                    {"ok": False, "message": "判型结果仅支持：%s" % "/".join(_valid_judge_verdicts())},
                    status_code=400)
            fields["判型结果"] = verdict
        if req.region is not None:
            fields["地区"] = req.region.strip()
        if req.observation is not None:
            fields["观察标签"] = req.observation.strip()
        if req.follow_status is not None:
            resp = _feishu_api(
                "GET",
                f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}")
            rec = (resp.get("data") or {}).get("record") or {}
            if not rec:
                return JSONResponse({"ok": False, "message": "线索不存在"}, status_code=404)
            if not _is_record_claimer(user_info, rec.get("fields") or {}):
                return JSONResponse({"ok": False, "message": "仅认领人可修改该客户"}, status_code=403)
            follow = req.follow_status.strip()
            if follow not in LEAD_FOLLOW_STATUS_OPTIONS:
                return JSONResponse(
                    {"ok": False, "message": "跟进状态仅支持：%s" % "/".join(LEAD_FOLLOW_STATUS_OPTIONS)},
                    status_code=400)
            fields["跟进状态"] = follow
        rejected = _apply_extra_lead_fields(tid, req.extra_fields, fields)
        if rejected is not None:
            return rejected
        if not fields:
            return {"ok": True, "message": "无需要更新的内容"}
        _feishu_api(
            "PUT",
            f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
            {"fields": fields})
        _invalidate_leads_cache()

        # 状态转为「已转客户」时，自动在客户表建档（同邮箱不重复创建）。
        # 建档失败不阻断线索状态更新（仅日志记录），客户可在客户分级页补建。
        customer_created = False
        if fields.get("状态") == "已转客户":
            try:
                from app import business
                lead = None
                for ld in _fetch_leads(force_refresh=True):
                    if ld.get("record_id") == record_id:
                        lead = ld
                        break
                if lead:
                    _, created = business.ensure_customer_from_lead(lead)
                    customer_created = created
            except Exception as ce:
                print(f"[leads] 转客户自动建档失败（不阻断状态更新）{record_id}: {ce}")
        payload = {"ok": True, "customer_created": customer_created}
        if req.email is not None or fields.get("状态") == "已转客户":
            payload.update(_identify_after_customer_save(user_info))
        return payload
    except Exception as e:
        print(f"[leads] 更新线索失败（{record_id}）: {e}")
        return JSONResponse({"ok": False, "message": f"更新线索失败：飞书线索服务暂时不可用（{e}）"},
                            status_code=502)


@app.delete("/api/leads/{record_id}")
async def api_leads_delete(record_id: str, request: Request):
    """删除线索记录。admin 可删任意；普通销售仅可删本人认领的记录。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"detail": "未登录或登录已过期"}, status_code=401)
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    try:
        leads = _fetch_leads(force_refresh=True)
        target = None
        for ld in leads:
            if ld.get("record_id") == record_id:
                target = ld
                break
        if not target:
            return JSONResponse({"detail": "线索记录不存在或已被删除"}, status_code=404)
        is_admin = canonical_role(user_info.get("role")) in MANAGER_ROLES
        claimer = (target.get("认领人") or "").strip()
        my_name = (user_info.get("name") or user_info.get("username") or "").strip()
        if not is_admin and claimer != my_name:
            return JSONResponse(
                {"detail": "仅可删除本人认领的线索；他人线索请联系管理员"}, status_code=403)
        tid = _ensure_leads_table()
        try:
            _feishu_api(
                "DELETE",
                f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}")
        except RuntimeError as e:
            # 飞书记录已不存在视为删除成功（幂等），其余错误抛出
            if "HTTP 404" not in str(e):
                raise
        _invalidate_leads_cache()
        return {"ok": True}
    except Exception as e:
        print(f"[leads] 删除线索失败（{record_id}）: {e}")
        return JSONResponse({"detail": f"删除失败：飞书线索服务暂时不可用（{e}）"},
                            status_code=502)


# ============================================================
# 线索邮箱智能查找：搜索引擎找官网 -> 抓官网/联系页/新闻原文 -> 正则提取邮箱
# 仅用标准库 urllib/re/html/json，不引入新依赖。结果供人工审核采用，不自动落库。
# ============================================================
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_EMAIL_FETCH_TIMEOUT = 8          # 单个 HTTP 请求超时（秒）
_FIND_EMAIL_BUDGET = 35.0         # 整体时间预算（秒），到点即返回已收集结果
_FIND_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
_BAD_SITE_MARKS = ("duckduckgo.com", "duck.com", "google.com/search", "bing.com/search",
                   "facebook.com/search", "amazon.com/s", "youtube.com/results")
# 社媒/招聘/百科/平台站：不作为候选官网
_EMAIL_SKIP_HOST_KEYWORDS = (
    "facebook.com", "linkedin.com", "instagram.com", "youtube.com", "x.com",
    "twitter.com", "wikipedia.org", "indeed.com", "glassdoor.com",
    "duckduckgo.com", "bing.com", "microsoft.com", "google.com",
    "yelp.com", "yellowpages.com", "bloomberg.com", "crunchbase.com",
    "amazon.", "reddit.com", "pinterest.com", "tiktok.com",
)
_EMAIL_BAD_DOMAINS = (
    "example.com", "example.org", "sentry.io", "wordpress.org", "w3.org",
    "schema.org", "sentry.wtf",
)
_EMAIL_BAD_DOMAIN_KEYWORDS = ("schema", "wordpress", "w3.org", "sentry")
# 图片/样式误匹配的邮箱式字符串域名后缀
_EMAIL_IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp", ".ico")


# 带 CookieJar 的全局 opener：跟随 302/301 并保存 cookie，
# 应对 Bing 等搜索引擎在数据中心 IP 上的「302 挑战 + Set-Cookie」反爬
import urllib.request as _ur_mod
import http.cookiejar as _cookiejar_mod
_web_cookiejar = _cookiejar_mod.CookieJar()
_web_opener = _ur_mod.build_opener(_ur_mod.HTTPCookieProcessor(_web_cookiejar))
_web_opener.addheaders = [
    ("User-Agent", _FIND_UA),
    ("Accept", "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"),
    ("Accept-Language", "en-US,en;q=0.9,zh-CN;q=0.8"),
]


def _request_url(url: str) -> str:
    """请求行只能是 ASCII。路径和查询里的非 ASCII 按 UTF-8 百分号编码，结构字符保留。"""
    from urllib.parse import quote, unquote
    return quote(unquote(url or ""), safe=":/?&=#")


def _http_fetch(url: str, timeout: int = _EMAIL_FETCH_TIMEOUT):
    """带浏览器 UA + cookie 的 GET，跟随重定向。只请求一次。

    反爬拦截和登录/付费墙抛 FetchRefusal，调用方不得重试、不得换入口再绕。
    超时、DNS、SSL、乱码仍抛原来的异常，那是技术故障，可以重试、可以修。
    非 HTML 时返回 (url, "")。"""
    from app.judge.fetch_guard import fetch_once
    return fetch_once(_web_opener, _request_url(url), timeout)


def _http_get(url: str, timeout: int = _EMAIL_FETCH_TIMEOUT) -> str:
    """带浏览器 UA 的 GET，返回解码后的 HTML 文本；任何异常抛出由调用方吞掉。"""
    return _http_fetch(url, timeout)[1]


def _company_slug(company: str) -> str:
    """公司名 -> 域名 slug：去法律后缀（Inc/Ltd/LLC...）、去空格标点、小写。"""
    c = (company or "").lower()
    # 法律/公司后缀（先长后短，避免 Inc 误伤）
    for suf in ("limited", "company", "co.,ltd", "co. ltd", "corporation",
                "incorporated", "holdings", "group", "technologies",
                "technology", "solutions", "medical", "healthcare",
                "vet", "veterinary", "animal health", "pharmaceuticals",
                "pharma", "l.l.c", "llc", "ltd", "inc", "corp", "co.", "co",
                "gmbh", "pvt", "pte", "s.a.", "s.a", "s.r.l"):
        c = re.sub(r"[\s\.\-,]?" + re.escape(suf) + r"\.?$", "", c.strip())
    c = re.sub(r"[^a-z0-9]", "", c)
    return c


def _company_keywords(company: str) -> list:
    """公司名关键词（用于首页内容匹配）：去掉常见通用词与过短词。"""
    stop = {"the", "and", "of", "inc", "ltd", "llc", "corp", "co", "company",
            "group", "limited", "gmbh", "medical", "health", "healthcare",
            "vet", "veterinary", "animal", "pharmaceuticals", "pharma",
            "international", "global", "new", "usa", "us"}
    words = re.findall(r"[a-zA-Z0-9]+", (company or "").lower())
    return [w for w in words if len(w) >= 4 and w not in stop]


def _homepage_matches_company(html_text: str, company: str, slug: str) -> bool:
    """首页 title/正文包含公司关键词或 slug 即认定为该公司官网。"""
    if not html_text:
        return False
    m = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.I | re.S)
    head = ((m.group(1) if m else "") + " " + html_text[:40000]).lower()
    slug = (slug or "").lower()
    if len(slug) >= 4 and slug in head:
        return True
    for kw in _company_keywords(company):
        if kw in head:
            return True
    return False


def _validate_candidate_urls(urls: list, company: str, logs: list,
                             tag: str, deadline: float, limit: int = 2) -> list:
    """对候选 URL 取首页，验证是否为目标公司官网；返回命中的 host 列表（按注册域去重）。"""
    hosts = []
    seen_reg = set()
    for u in urls:
        if time.time() >= deadline or len(hosts) >= limit:
            break
        try:
            u = u.strip()
            if not u or not u.lower().startswith("http"):
                continue
            if u.lower().endswith(".pdf"):
                continue
            netloc = _host_of(u)
            if not netloc or _is_skippable_host(netloc):
                continue
            final_url, html_text = _http_fetch(u)
            final_host = _host_of(final_url) or netloc
            reg = _reg_host(final_host)
            if reg in seen_reg:
                continue
            if _homepage_matches_company(html_text, company, _company_slug(company)):
                seen_reg.add(reg)
                hosts.append(final_host)
        except Exception as e:
            logs.append(f"{tag} 校验 {_host_of(u) or u[:40]} 失败:{type(e).__name__}")
            continue
    return hosts


def _ddg_real_url(href: str) -> str:
    """DuckDuckGo 跳转链接 //duckduckgo.com/l/?uddg=<编码URL>&... -> 真实 URL。"""
    try:
        from urllib.parse import urlparse, parse_qs, unquote
        p = urlparse("https:" + href if href.startswith("//") else href)
        qs = parse_qs(p.query)
        u = qs.get("uddg", [""])[0]
        if u:
            return unquote(u)
    except Exception:
        pass
    return href


def _search_ddg(company: str) -> list:
    """DuckDuckGo HTML 版搜索，返回结果真实 URL 列表。"""
    import urllib.parse as _up
    import urllib.request as _ur
    q = _up.urlencode({"q": company + " official website contact"})
    url = "https://html.duckduckgo.com/html/?" + q
    req = _ur.Request(url, headers={"User-Agent": _FIND_UA,
                                    "Accept-Language": "en-US,en;q=0.9"})
    with _ur.urlopen(req, timeout=_EMAIL_FETCH_TIMEOUT) as r:
        html_text = r.read(1_500_000).decode("utf-8", "ignore")
    out = []
    for m in re.finditer(
            r'<a[^>]+class="result__a"[^>]+href="([^"]+)"', html_text):
        u = _ddg_real_url(m.group(1))
        if u and u not in out:
            out.append(u)
    return out


def _search_bing(company: str) -> list:
    """Bing 搜索（末级降级）：用 CookieJar opener 跟随 302 挑战/重定向后解析外链。"""
    import urllib.parse as _up
    from urllib.parse import urlparse
    q = _up.urlencode({"q": company + " contact email"})
    url = "https://www.bing.com/search?" + q
    with _web_opener.open(url, timeout=_EMAIL_FETCH_TIMEOUT) as r:
        html_text = r.read(1_500_000).decode("utf-8", "ignore")
    out = []
    for m in re.finditer(r'<a[^>]+href="(https?://[^"]+)"', html_text):
        u = m.group(1)
        try:
            host = urlparse(u).netloc.lower()
        except Exception:
            continue
        if not host or "bing.com" in host or "microsoft.com" in host or \
           "baidu.com" in host or "zhihu.com" in host or "sogou.com" in host:
            continue
        if u not in out:
            out.append(u)
    return out


def _discover_by_guess(company: str, logs: list, deadline: float) -> list:
    """第 1 级：直猜域名（slug.com/.org + http 兜底），首页内容匹配即认定官网。"""
    tag = "直猜域名"
    slug = _company_slug(company)
    if len(slug) < 4:
        logs.append(f"{tag}:公司名过短跳过")
        return []
    candidates = [
        f"https://www.{slug}.com/",
        f"https://{slug}.com/",
        f"https://www.{slug}.org/",
        f"https://{slug}.org/",
        f"http://www.{slug}.com/",
        f"http://{slug}.com/",
    ]
    return _validate_candidate_urls(candidates, company, logs, tag, deadline, limit=1)


def _search_ddg_ia(company: str) -> list:
    """第 2 级：DuckDuckGo Instant Answer API（机房友好），收集 Abstract/Results/Related 中的 URL。"""
    import urllib.parse as _up
    import urllib.request as _ur
    q = _up.urlencode({"q": company, "format": "json",
                       "no_html": "1", "no_redirect": "1"})
    url = "https://api.duckduckgo.com/?" + q
    req = _ur.Request(url, headers={"User-Agent": _FIND_UA})
    with _ur.urlopen(req, timeout=_EMAIL_FETCH_TIMEOUT) as r:
        data = json.loads(r.read(500_000).decode("utf-8", "ignore"))
    urls = []

    def collect(node):
        if isinstance(node, dict):
            for k in ("AbstractURL", "FirstURL", "OfficialSiteURL"):
                v = node.get(k)
                if isinstance(v, str) and v.startswith("http") and v not in urls:
                    urls.append(v)
            # Results / RelatedTopics 可能嵌套
            for v in node.values():
                if isinstance(v, (list, dict)):
                    collect(v)
        elif isinstance(node, list):
            for it in node:
                collect(it)
    collect(data)
    return urls


def _discover_by_ddg_ia(company: str, logs: list, deadline: float) -> list:
    try:
        urls = _search_ddg_ia(company)
        if not urls:
            logs.append("DDG-IA:无结果")
            return []
        return _validate_candidate_urls(urls, company, logs, "DDG-IA", deadline)
    except Exception as e:
        logs.append(f"DDG-IA:{type(e).__name__}")
        return []


def _search_wikipedia(company: str) -> list:
    """第 3 级：Wikipedia API（机房友好）。搜索词条 -> parse externlinks 取官网外链。"""
    import urllib.parse as _up
    import urllib.request as _ur
    base = "https://en.wikipedia.org/w/api.php?"
    # 1) 搜索词条
    q = _up.urlencode({"action": "query", "list": "search",
                       "srsearch": company, "format": "json", "srlimit": "1"})
    req = _ur.Request(base + q, headers={"User-Agent": _FIND_UA})
    with _ur.urlopen(req, timeout=_EMAIL_FETCH_TIMEOUT) as r:
        data = json.loads(r.read(300_000).decode("utf-8", "ignore"))
    hits = data.get("query", {}).get("search", [])
    if not hits:
        return []
    title = hits[0].get("title", "")
    # 2) 取该页外链
    q2 = _up.urlencode({"action": "parse", "page": title,
                        "prop": "externlinks", "format": "json",
                        "limit": "30"})
    req2 = _ur.Request(base + q2, headers={"User-Agent": _FIND_UA})
    with _ur.urlopen(req2, timeout=_EMAIL_FETCH_TIMEOUT) as r2:
        d2 = json.loads(r2.read(500_000).decode("utf-8", "ignore"))
    urls = []
    for link in d2.get("parse", {}).get("externlinks", []):
        for v in link.values():
            if isinstance(v, str) and v.startswith("http") and v not in urls:
                urls.append(v)
    return urls


def _discover_by_wikipedia(company: str, logs: list, deadline: float) -> list:
    try:
        urls = _search_wikipedia(company)
        if not urls:
            logs.append("Wikipedia:无词条或外链")
            return []
        return _validate_candidate_urls(urls, company, logs, "Wikipedia", deadline)
    except Exception as e:
        logs.append(f"Wikipedia:{type(e).__name__}")
        return []


def _discover_by_search_engines(company: str, logs: list, deadline: float) -> list:
    """第 4 级（末级）：DDG HTML + Bing（CookieJar 跟随 302），结果链接取首页验证。"""
    urls = []
    try:
        for u in _search_ddg(company):
            if u not in urls:
                urls.append(u)
    except Exception as e:
        logs.append(f"DDG-HTML:{type(e).__name__}")
    try:
        for u in _search_bing(company):
            if u not in urls:
                urls.append(u)
    except Exception as e:
        logs.append(f"Bing:{type(e).__name__}")
    if not urls:
        return []
    return _validate_candidate_urls(urls, company, logs, "搜索引擎", deadline)


def _discover_official_hosts(company: str, deadline: float):
    """多级降级发现官网域名。返回 (hosts, logs)。
    顺序：直猜域名 -> DDG Instant Answer -> Wikipedia -> DDG HTML/Bing。
    任一级命中即返回；各级失败原因记入 logs 供 502 排查。"""
    logs = []
    hosts = _discover_by_guess(company, logs, deadline)
    if hosts or time.time() >= deadline:
        if not hosts:
            logs.append("直猜域名无命中")
        return hosts, logs
    hosts = _discover_by_ddg_ia(company, logs, deadline)
    if hosts or time.time() >= deadline:
        return hosts, logs
    hosts = _discover_by_wikipedia(company, logs, deadline)
    if hosts or time.time() >= deadline:
        return hosts, logs
    hosts = _discover_by_search_engines(company, logs, deadline)
    return hosts, logs


def _host_of(url: str) -> str:
    from urllib.parse import urlparse
    try:
        return (urlparse(url).netloc or "").lower().split(":")[0]
    except Exception:
        return ""


def _reg_host(host: str) -> str:
    """取注册域名近似值（去 www. 等前缀与端口；多级域名取末两段，country-level 例外不细分）。"""
    h = (host or "").lower().split(":")[0]  # 去端口
    if h.startswith("www."):
        h = h[4:]
    parts = h.split(".")
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return h


def _is_skippable_host(host: str) -> bool:
    h = (host or "").lower()
    return any(k in h for k in _EMAIL_SKIP_HOST_KEYWORDS)


def _candidate_official_domains(urls: list) -> list:
    """从搜索结果 URL 中挑前 4 个候选官网域名（去社媒/招聘/百科/PDF，按注册域去重）。"""
    from urllib.parse import urlparse
    seen = set()
    domains = []
    for u in urls:
        try:
            if not u or not u.lower().startswith("http"):
                continue
            low = u.lower()
            if low.endswith(".pdf") or ".pdf?" in low or "/pdf/" in low:
                continue
            netloc = (urlparse(u).netloc or "").lower()  # 含端口（本地/非常规环境兼容）
            host = netloc.split(":")[0]
            if not host or _is_skippable_host(host):
                continue
            reg = _reg_host(host)
            if reg in seen:
                continue
            seen.add(reg)
            domains.append(netloc or host)
        except Exception:
            continue
        if len(domains) >= 4:
            break
    return domains


def _abs_url(base: str, link: str) -> str:
    from urllib.parse import urljoin
    try:
        return urljoin(base, link)
    except Exception:
        return ""


def _crawl_official_site(host: str, deadline: float) -> list:
    """抓官网首页 + 首页中联系/关于链接（每域名最多 5 页），返回 [{url, html}]。
    支持多语言联系页路径（/kontakt, /contatti, /contacto 等）及导航中发现的更多联系页。"""
    pages = []
    if time.time() > deadline:
        return pages
    from app.judge.fetch_guard import FetchRefusal

    home_html = ""
    home = "https://" + host + "/"
    try:
        home_html = _http_get(home)
    except FetchRefusal:
        return pages
    except Exception:
        home_html = ""
    if not home_html:
        # 只有技术故障或空页才换 http。对方拒绝不再试第二个入口。
        home = "http://" + host + "/"
        try:
            home_html = _http_get(home)
        except FetchRefusal:
            return pages
        except Exception:
            return pages
    if not home_html:
        return pages
    pages.append({"url": home, "html": home_html})
    if time.time() > deadline:
        return pages
    # 从首页提取联系/关于链接（支持多语言）
    sub_links = []
    seen = {pages[0]["url"]}
    for m in re.finditer(r'href=["\']([^"\']+)["\']', pages[0]["html"], re.I):
        link = m.group(1).strip()
        low = link.lower()
        if not re.search(r'(/contact|contact-|/about|about-|contactus|/kontakt|/contatti|/contacto|/contactez-nous|get-in-touch|reach-us|/imprint|/impressum)', low):
            continue
        if low.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        absu = _abs_url(pages[0]["url"], link)
        if not absu or not absu.startswith("http"):
            continue
        if _reg_host(_host_of(absu)) != _reg_host(host):
            continue  # 只抓同域页面
        if absu.rstrip("/") in seen or absu in seen:
            continue
        seen.add(absu.rstrip("/"))
        sub_links.append(absu)
        if len(sub_links) >= 4:  # 首页 + 4 个子页 = 每域名最多 5 页
            break
    for su in sub_links:
        if time.time() > deadline:
            break
        try:
            txt = _http_get(su)
            if txt:
                pages.append({"url": su, "html": txt})
        except FetchRefusal:
            break
        except Exception:
            continue
    return pages


def _is_valid_email(em: str) -> bool:
    """过滤示例域名、图片误匹配、schema/wordpress 等噪声、超长邮箱。"""
    low = em.lower()
    if len(em) > 40:
        return False
    dom = low.split("@", 1)[1] if "@" in low else ""
    if not dom:
        return False
    if any(dom == d or dom.endswith("." + d) for d in _EMAIL_BAD_DOMAINS):
        return False
    if any(k in dom for k in _EMAIL_BAD_DOMAIN_KEYWORDS):
        return False
    if any(dom.endswith(suf) for suf in _EMAIL_IMAGE_SUFFIXES):
        return False
    # 域名末段必须是纯字母（正则已保证 {2,}），再排掉数字 TLD 误匹配
    tld = dom.rsplit(".", 1)[-1]
    if not tld.isalpha():
        return False
    return True


def _scan_emails(html_text: str, source_url: str, out: list, seen: set):
    """从单页 HTML 提取邮箱并登记来源（out 追加，seen 去重）。
    增强：Cloudflare cf-email 解码 + [at][dot] 混淆还原 + HTML 实体反转义。"""
    try:
        import html as _html_mod
        txt = _html_mod.unescape(html_text or "")
        raw_emails = set(_EMAIL_RE.findall(txt))
        # Cloudflare cf-email 解码
        for mm in _CF_EMAIL_RE.finditer(html_text or ""):
            d = _decode_cf_email(mm.group(1))
            if "@" in d:
                raw_emails.add(d)
        # [at][dot] 混淆还原
        for mm in _AT_DOT_RE.finditer(txt):
            cand = f"{mm.group(1)}@{mm.group(2)}.{mm.group(3)}"
            raw_emails.add(cand)
        for em in raw_emails:
            if em in seen or not _is_valid_email(em):
                continue
            seen.add(em)
            out.append({
                "email": em,
                "source_url": source_url,
                "host": _host_of(source_url),
            })
    except Exception:
        pass


def find_lead_email_candidates(company: str, signal_url: str = "") -> dict:
    """核心查找流程（供接口与本地测试直接调用）。
    返回 {ok, candidates:[{email,source_url,host,kind}], message?}。
    搜索引擎全部失败抛 RuntimeError（接口层转 502）。"""
    import html as _html
    deadline = time.time() + _FIND_EMAIL_BUDGET

    # 1) 多级降级找官网域名：直猜域名 -> DDG-IA -> Wikipedia -> DDG HTML/Bing
    #    数据中心 IP 常被搜索引擎拦截，直猜与 API 类入口机房友好，故优先。
    official_hosts, discover_logs = _discover_official_hosts(company, deadline)
    official_regs = {_reg_host(h) for h in official_hosts}
    print(f"[find-email] 官网发现（{company}）: {official_hosts or '无'} | {' ; '.join(discover_logs)}")

    found = []
    seen = set()

    # 3) 新闻原文页（新闻稿常含媒体联系邮箱），失败忽略
    su = (signal_url or "").strip()
    if su and time.time() < deadline:
        try:
            txt = _http_get(su)
            if txt:
                _scan_emails(txt, su, found, seen)
        except Exception as e:
            print(f"[find-email] 原文页抓取失败（{su[:80]}）: {e}")

    # 4) 逐个官网：首页 + 联系/关于页，每域最多 3 页
    for host in official_hosts:
        if time.time() >= deadline or len(found) >= 8:
            break
        try:
            pages = _crawl_official_site(host, deadline)
        except Exception as e:
            print(f"[find-email] 官网抓取失败（{host}）: {e}")
            continue
        reg = _reg_host(host)
        for pg in pages:
            # 扫描前先反转义 HTML 实体（&amp; 等），保证邮箱完整
            _scan_emails(_html.unescape(pg["html"]), pg["url"], found, seen)
            # kind 标记：来源域名属于搜索结果官网域 -> 官网，否则（原文页）-> 新闻原文
        # 标记本轮官网抓到的邮箱
        for item in found:
            if "kind" in item:
                continue
            if _reg_host(item.get("host", "")) == reg:
                item["kind"] = "官网"

    # 未标 kind 的（来自新闻原文页或非官网域）统一为「新闻原文」
    for item in found:
        item.setdefault("kind", "新闻原文")
        # 兜底：若来源域恰好命中某官网注册域，归为官网
        if item["kind"] == "新闻原文" and \
                _reg_host(item.get("host", "")) in official_regs:
            item["kind"] = "官网"

    # 官网候选排前面，同类按发现顺序
    found.sort(key=lambda x: 0 if x.get("kind") == "官网" else 1)
    candidates = found[:5]
    if not candidates:
        if official_hosts:
            # 找到了官网但页面未提取到邮箱：属正常空结果
            return {"ok": True, "candidates": [],
                    "message": "未在公开网页自动找到邮箱，可手动搜索或查看原文联系页"}
        # 官网发现链路全失败（数据中心被拦/超时等）：抛错附各级原因，供接口返回 502 排查
        reason = "；".join(discover_logs) if discover_logs else "全部入口无响应"
        if len(reason) > 200:
            reason = reason[:200]
        raise RuntimeError(f"官网发现失败：{reason}")
    return {"ok": True, "candidates": candidates}


@app.post("/api/leads/find-email")
async def api_leads_find_email(req: LeadFindEmailRequest, request: Request):
    """智能查找线索联系邮箱：自动搜官网/联系页/新闻原文，返回候选供人工审核采用。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"detail": "未登录或登录已过期"}, status_code=401)
    record_id = (req.record_id or "").strip()
    if not record_id:
        return JSONResponse({"detail": "缺少 record_id"}, status_code=400)
    try:
        tid = _ensure_leads_table()
        resp = _feishu_api(
            "GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}")
        rec = resp.get("data", {}).get("record") or {}
        fields = rec.get("fields", {})
        company = _tv(fields.get("公司/机构")).strip()
        signal_url = _tv(fields.get("搜索来源")).strip()
    except Exception as e:
        print(f"[find-email] 读取线索记录失败（{record_id}）: {e}")
        return JSONResponse({"detail": f"读取线索失败：飞书线索服务暂时不可用（{e}）"},
                            status_code=502)
    # 前端输入框里未保存的公司名优先；为空再退回飞书记录里的值
    company = (getattr(req, "company", "") or "").strip() or company
    if not company:
        return JSONResponse({"detail": "请先填写公司/机构名再查找邮箱"}, status_code=400)
    try:
        result = find_lead_email_candidates(company, signal_url)
    except RuntimeError as e:
        # 官网发现链路全失败：detail 附各级原因（截断 200 字符），便于线上排查
        print(f"[find-email] 搜索服务失败（{company}）: {e}")
        reason = str(e)
        if len(reason) > 200:
            reason = reason[:200]
        return JSONResponse(
            {"detail": f"搜索服务暂不可用，请稍后重试或手动搜索（{reason}）"},
            status_code=502)
    except Exception as e:
        print(f"[find-email] 查找异常（{company}）: {e}")
        return JSONResponse({"detail": "搜索服务暂不可用，请稍后重试或手动搜索"},
                            status_code=502)
    return result


@app.post("/api/products")
async def api_product_create(req: ProductUpsertRequest, request: Request):
    denied = _require_login(request)
    if denied:
        return denied
    blocked = _reject_viewer(_verify_token(_get_token_from_request(request) or ""))
    if blocked:
        return blocked
    import urllib.request as _ur
    try:
        fields = {"product_model": req.product_model, "product_name_cn": req.product_name,
                  "category": req.category, "main_selling_point": req.main_selling_point,
                  "product_image_url": req.product_image_url, "status": req.status or "active"}
        rq = _ur.Request(
            f"https://open.feishu.cn/open-apis/bitable/v1/apps/{FEISHU_ATK}/tables/{FEISHU_TID}/records",
            data=json.dumps({"fields": fields}).encode(), headers=_feishu_headers(), method="POST")
        with _ur.urlopen(rq, timeout=15) as r:
            resp = json.loads(r.read())
        rec = resp.get("data", {}).get("record", {})
        fl = rec.get("fields", {})
        _invalidate_products_cache()
        return {"record_id": rec.get("record_id", ""),
                "product_model": _tv(fl.get("product_model", req.product_model)),
                "product_name": _tv(fl.get("product_name_cn", fl.get("product_name", req.product_name))),
                "category": _tv(fl.get("category", req.category)),
                "main_selling_point": _tv(fl.get("main_selling_point", req.main_selling_point)),
                "product_image_url": _tv(fl.get("product_image_url", req.product_image_url)),
                "status": _tv(fl.get("status", req.status))}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/api/products/{record_id}")
async def api_product_update(record_id: str, req: ProductUpsertRequest, request: Request):
    denied = _require_login(request)
    if denied:
        return denied
    blocked = _reject_viewer(_verify_token(_get_token_from_request(request) or ""))
    if blocked:
        return blocked
    import urllib.request as _ur
    try:
        fields = {}
        if req.product_model: fields["product_model"] = req.product_model
        if req.product_name: fields["product_name_cn"] = req.product_name
        if req.category: fields["category"] = req.category
        if req.main_selling_point: fields["main_selling_point"] = req.main_selling_point
        if req.product_image_url: fields["product_image_url"] = req.product_image_url
        rq = _ur.Request(
            f"https://open.feishu.cn/open-apis/bitable/v1/apps/{FEISHU_ATK}/tables/{FEISHU_TID}/records/{record_id}",
            data=json.dumps({"fields": fields}).encode(), headers=_feishu_headers(), method="PUT")
        with _ur.urlopen(rq, timeout=15) as r:
            resp = json.loads(r.read())
        rec = resp.get("data", {}).get("record", {})
        fl = rec.get("fields", {})
        _invalidate_products_cache()
        return {"record_id": record_id,
                "product_model": _tv(fl.get("product_model", req.product_model)),
                "product_name": _tv(fl.get("product_name_cn", fl.get("product_name", req.product_name))),
                "category": _tv(fl.get("category", req.category)),
                "main_selling_point": _tv(fl.get("main_selling_point", req.main_selling_point)),
                "product_image_url": _tv(fl.get("product_image_url", req.product_image_url)),
                "status": _tv(fl.get("status", req.status))}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/api/products/{record_id}")
async def api_product_delete(record_id: str, request: Request):
    denied = _require_login(request)
    if denied:
        return denied
    blocked = _reject_viewer(_verify_token(_get_token_from_request(request) or ""))
    if blocked:
        return blocked
    import urllib.request as _ur
    try:
        rq = _ur.Request(
            f"https://open.feishu.cn/open-apis/bitable/v1/apps/{FEISHU_ATK}/tables/{FEISHU_TID}/records/{record_id}",
            headers=_feishu_headers(), method="DELETE")
        with _ur.urlopen(rq, timeout=15) as r:
            json.loads(r.read())
        _invalidate_products_cache()
        return {"status": "ok", "record_id": record_id}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/cutout")
async def api_cutout(request: Request):
    """Accept image upload, remove background via rembg, return transparent PNG URL."""
    denied = _require_login(request)
    if denied:
        return denied
    blocked = _reject_viewer(_verify_token(_get_token_from_request(request) or ""))
    if blocked:
        return blocked
    try:
        form = await request.form()
        file = form.get("file")
        if not file or not hasattr(file, "read"):
            raise HTTPException(status_code=400, detail="No file provided")
        file_data = await file.read()
        if not file_data:
            raise HTTPException(status_code=400, detail="Empty file")

        # Remove background
        from rembg import remove
        from PIL import Image
        import io as _io
        input_img = Image.open(_io.BytesIO(file_data))
        if input_img.mode not in ("RGB", "RGBA"):
            input_img = input_img.convert("RGBA" if "A" in input_img.getbands() else "RGB")
        # Downscale to avoid OOM on 512MB Railway instance (rembg is memory-heavy)
        max_dim = 1400
        w, h = input_img.size
        if max(w, h) > max_dim:
            scale = max_dim / float(max(w, h))
            input_img = input_img.resize((int(w*scale), int(h*scale)), Image.LANCZOS)
        output_img = remove(input_img)
        buf = _io.BytesIO()
        output_img.save(buf, format="PNG", optimize=True)
        cutout_bytes = buf.getvalue()

        # Upload to freeimage
        import urllib.request as _ur
        import uuid
        boundary = uuid.uuid4().hex
        filename = f"cutout_{uuid.uuid4().hex[:8]}.png"
        body = _build_multipart(boundary, cutout_bytes, filename)
        rq = _ur.Request(
            "https://freeimage.host/api/1/upload",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        with _ur.urlopen(rq, timeout=60) as r:
            resp = json.loads(r.read())
        if resp and resp.get("image") and resp["image"].get("url"):
            return {"url": resp["image"]["url"], "status": "ok"}
        raise HTTPException(status_code=502, detail="Failed to upload cutout result")
    except HTTPException:
        raise
    except ImportError as e:
        raise HTTPException(status_code=500, detail=f"rembg not available: {e}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# 产品图实际用到的主机：
# - iili.io：两边 frontend 的 PRODUCT_IMAGE_MAP / 品牌图，以及 freeimage 返回的图片 CDN
# - freeimage.host：产品图上传与抠图结果所在图床
# - feishu.cn：index.html proxyImg 仅代理 feishu.cn/file/ 素材链接（含子域名）
_PROXY_IMAGE_HOSTS = ("iili.io", "freeimage.host", "feishu.cn")


def _proxy_image_denied():
    return JSONResponse({"ok": False, "message": "图片地址不在允许范围内"}, status_code=400)


def _proxy_host_allowed(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    for allowed in _PROXY_IMAGE_HOSTS:
        if host == allowed or host.endswith("." + allowed):
            return True
    return False


def _proxy_ip_blocked(ip) -> bool:
    import ipaddress
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address):
        if ip in ipaddress.ip_network("100.64.0.0/10"):
            return True
        if ip == ipaddress.ip_address("100.100.100.200"):
            return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    )


def _proxy_url_rejection(url: str):
    """允许则返回 None，否则返回拒绝原因（仅供内部判断，不回显给客户端）。"""
    import ipaddress
    import socket
    from urllib.parse import urlparse

    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
        return "scheme"
    host = parsed.hostname
    if not host:
        return "host"
    host_l = host.lower().rstrip(".")
    if (
        host_l in ("localhost", "metadata", "instance-data")
        or host_l.endswith(".localhost")
        or host_l.endswith(".internal")
        or "metadata" in host_l
    ):
        return "metadata"
    try:
        ip = ipaddress.ip_address(host_l)
    except ValueError:
        ip = None
    if ip is not None:
        if _proxy_ip_blocked(ip):
            return "blocked-ip"
        return "ip-not-allowlisted"
    if not _proxy_host_allowed(host_l):
        return "host"
    if host_l == "feishu.cn" or host_l.endswith(".feishu.cn"):
        if "/file/" not in (parsed.path or ""):
            return "feishu-path"
    try:
        infos = socket.getaddrinfo(host_l, None)
    except socket.gaierror:
        return "dns"
    if not infos:
        return "dns"
    for info in infos:
        addr = info[4][0]
        if "%" in addr:
            addr = addr.split("%", 1)[0]
        try:
            resolved = ipaddress.ip_address(addr)
        except ValueError:
            return "dns"
        if _proxy_ip_blocked(resolved):
            return "resolved-private"
    return None


async def _proxy_fetch_image(url: str):
    """只跟随仍在允许列表内的重定向，避免开放重定向打到内网。"""
    import httpx
    from urllib.parse import urljoin

    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        current = url
        for _ in range(4):
            if _proxy_url_rejection(current):
                return None
            resp = await client.get(current)
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("location")
                if not loc:
                    return None
                current = urljoin(current, loc)
                continue
            resp.raise_for_status()
            return resp
    return None


@app.get("/api/proxy-image")
async def api_proxy_image(url: str, request: Request):
    """Proxy image to avoid CORS taint on canvas. Returns image bytes with CORS headers."""
    denied = _require_login(request)
    if denied:
        return denied
    import os as _os
    if url.startswith("/") and not url.startswith("//"):
        from fastapi.responses import FileResponse
        _base = _os.path.dirname(_os.path.dirname(__file__))
        _safe = _os.path.normpath(_os.path.join(_base, url.lstrip("/")))
        _uploads = _os.path.join(_base, "uploads")
        if _safe.startswith(_uploads + _os.sep) and _os.path.isfile(_safe):
            return FileResponse(_safe)
        raise HTTPException(status_code=404, detail="local file not found")
    if _proxy_url_rejection(url):
        return _proxy_image_denied()
    try:
        resp = await _proxy_fetch_image(url)
        if resp is None:
            return _proxy_image_denied()
        from fastapi.responses import Response
        content_type = resp.headers.get("content-type", "image/png")
        return Response(
            content=resp.content,
            media_type=content_type,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Cache-Control": "public, max-age=86400",
            },
        )
    except Exception:
        raise HTTPException(status_code=502, detail="Proxy failed")


@app.post("/api/upload-image")
async def api_upload_image(request: Request):
    denied = _require_login(request)
    if denied:
        return denied
    blocked = _reject_viewer(_verify_token(_get_token_from_request(request) or ""))
    if blocked:
        return blocked
    import urllib.request as _ur
    import uuid
    try:
        form = await request.form()
        file = form.get("file")
        if not file or not hasattr(file, "read"):
            raise HTTPException(status_code=400, detail="No file provided")
        file_data = await file.read()
        filename = file.filename or "upload.png"
        boundary = uuid.uuid4().hex
        body = _build_multipart(boundary, file_data, filename)
        rq = _ur.Request("https://freeimage.host/api/1/upload", data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"}, method="POST")
        with _ur.urlopen(rq, timeout=30) as r:
            resp = json.loads(r.read())
        if resp and resp.get("image") and resp["image"].get("url"):
            return {"url": resp["image"]["url"], "status": "ok"}
        err = resp.get("error", {}).get("message", "Upload failed") if resp else "Upload failed"
        raise HTTPException(status_code=502, detail=err)
    except HTTPException: raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

def _build_multipart(boundary, file_data, filename):
    api_key = os.getenv("FREEIMAGE_API_KEY", "6d207e02198a847aa98d0a2a901485a5").encode()
    CRLF = b"\r\n"
    parts = [b"--" + boundary.encode(),
        b'Content-Disposition: form-data; name="key"', b"", api_key,
        b"--" + boundary.encode(),
        b'Content-Disposition: form-data; name="action"', b"", b"upload",
        b"--" + boundary.encode(),
        b'Content-Disposition: form-data; name="type"', b"", b"file",
        b"--" + boundary.encode(),
        b'Content-Disposition: form-data; name="source"; filename="' + filename.encode() + b'"',
        b"Content-Type: application/octet-stream", b"", file_data,
        b"--" + boundary.encode() + b"--"]
    return CRLF.join(parts)

_products_cache = {"data": None, "ts": 0.0}
_PRODUCTS_CACHE_TTL = 300  # 产品表基本静态，5 分钟


def _invalidate_products_cache():
    _products_cache["data"] = None
    _products_cache["ts"] = 0.0


@app.get("/api/products")
async def api_products_list():
    import urllib.request as _ur
    now = time.time()
    if _products_cache["data"] is not None and now - _products_cache["ts"] < _PRODUCTS_CACHE_TTL:
        return _products_cache["data"]
    try:
        _tk=_feishu_token()
        _all=[]
        _pt=None
        while True:
            _u=f"https://open.feishu.cn/open-apis/bitable/v1/apps/{FEISHU_ATK}/tables/{FEISHU_TID}/records?page_size=500"
            if _pt:
                _u+=f"&page_token={_pt}"
            _rq=_ur.Request(_u, headers={"Authorization":f"Bearer {_tk}"})
            with _ur.urlopen(_rq,timeout=15) as r:
                _d=json.loads(r.read())
            _all.extend(_d.get("data",{}).get("items",[]))
            if not _d.get("data",{}).get("has_more"):
                break
            _pt=_d.get("data",{}).get("page_token")
        def _tv(v):
            if v is None:
                return ""
            if isinstance(v,list):
                return ", ".join(str(x.get("text",x) if isinstance(x,dict) else x) for x in v)
            if isinstance(v,dict):
                return v.get("text",str(v))
            return str(v)
        ps=[]
        for it in _all:
            fl=it.get("fields",{})
            ps.append({
                "record_id":it.get("record_id",""),
                "product_model":_tv(fl.get("product_model","")),
                "product_name":_tv(fl.get("product_name_cn",fl.get("product_name",""))),
                "product_name_cn":_tv(fl.get("product_name_cn","")),
                "product_name_en":_tv(fl.get("product_name","")),
                "category":_tv(fl.get("category","")),
                "main_selling_point":_tv(fl.get("main_selling_point","")),
                "product_image_url":_tv(fl.get("product_image_url","")),
                "price_tier":_tv(fl.get("price_tier","")),
                "status":_tv(fl.get("status","")),
                "animal_weight_range":_tv(fl.get("animal_weight_range","")),
                "screen":_tv(fl.get("screen","")),
                "tidal_volume":_tv(fl.get("tidal_volume","")),
                "certifications":_tv(fl.get("certifications","")),
                "driving_mechanism":_tv(fl.get("driving_mechanism","")),
                "ventilation_modes":_tv(fl.get("ventilation_modes","")),
                "monitoring_params":_tv(fl.get("monitoring_params","")),
                "species":_tv(fl.get("species","")),
                "application_scenarios":_tv(fl.get("application_scenarios","")),
                "tech_specs":_tv(fl.get("tech_specs","")),
            })
        payload = {"items":ps,"total":len(ps)}
        _products_cache["data"] = payload
        _products_cache["ts"] = time.time()
        return payload
    except Exception as e:
        return {"items":[],"error":str(e)}

# ============================================================
# 市场洞察 / 新闻中心 API
# ============================================================
@app.get("/api/insights")
async def api_insights_list():
    from app import insights_store
    all_items = insights_store.get_items()
    # 线上只对外提供 RSS 真新闻；source='seed' 的 12 条手工快照仅用于
    # 前端离线兜底（文件里自带），不混入线上数据。RSS 为空时才退回种子。
    rss_items = [it for it in all_items if it.get("source") != "seed"]
    items = rss_items if rss_items else all_items
    return {
        "items": items,
        "total": len(items),
        "last_refresh": insights_store.status().get("last_refresh"),
    }

@app.post("/api/insights/refresh")
async def api_insights_refresh():
    """手动刷新：后台线程执行抓取+翻译（20s~2min），立即返回受理状态，
    前端轮询 /api/insights 等待数据更新；避免长请求阻塞事件循环。"""
    from app import insights_store

    if insights_store.status().get("refreshing"):
        return {"accepted": False, "reason": "refreshing"}
    # 限频检查（在发起线程前快速判定）
    import time as _time
    if _time.time() - insights_store._state.get("last_refresh_ts", 0) < insights_store.REFRESH_MIN_INTERVAL:
        remain = int(insights_store.REFRESH_MIN_INTERVAL -
                     (_time.time() - insights_store._state.get("last_refresh_ts", 0)))
        return {"accepted": False, "reason": "rate_limited", "remain_seconds": remain}

    def _run():
        try:
            insights_store.refresh(force=True)
        except Exception as e:
            print(f"[insights] 后台刷新失败: {e}")

    threading.Thread(target=_run, daemon=True).start()
    return {"accepted": True}

@app.get("/api/insights/status")
async def api_insights_status():
    from app import insights_store
    return insights_store.status()

@app.get("/api/signals")
async def api_signals_list(limit: str = "20", opp_type: Optional[str] = None):
    """销售商机信号：从洞察存储中筛出 is_opportunity=true 的条目，
    按日期倒序返回。数据随 /api/insights 刷新管线自动更新，不另建存储。
    query: limit（默认20，上限100）、opp_type（可选，按商机类型过滤）。"""
    from app import insights_store
    from app.insights_llm import OPP_LABELS, OPP_COLORS, OPP_TYPES

    # 与 /api/insights 一致：线上只对外提供 RSS 真新闻；种子快照不混入
    all_items = insights_store.get_items()
    rss_items = [it for it in all_items if it.get("source") != "seed"]
    base_items = rss_items if rss_items else all_items

    sig = [it for it in base_items
           if it.get("is_opportunity") and it.get("opp_type") in OPP_TYPES]
    if opp_type:
        opp_type = opp_type.strip()
        if opp_type in OPP_TYPES:
            sig = [it for it in sig if it.get("opp_type") == opp_type]
    sig.sort(key=lambda x: x.get("date", ""), reverse=True)
    total = len(sig)
    try:
        limit = max(1, min(int(limit), 100))
    except (TypeError, ValueError):
        limit = 20
    sig = sig[:limit]

    items = [{
        "id": it.get("id", ""),
        "title": it.get("title", ""),
        "summary": it.get("summary", ""),
        "opp_type": it.get("opp_type"),
        "opp_label": OPP_LABELS.get(it.get("opp_type"), "采购动态"),
        "opp_color": OPP_COLORS.get(it.get("opp_type"), "#5B21B6"),
        "org": it.get("opp_org", "") or "",
        "date": it.get("date", ""),
        "source": it.get("source", ""),
        "url": it.get("url", ""),
        "regions": it.get("regions") or ["global"],
        "category": it.get("category", ""),
        "categoryLabel": it.get("categoryLabel", ""),
        "lang": it.get("lang", ""),
    } for it in sig]

    # 附加线索认领状态（按搜索来源匹配有效线索）。
    # 飞书线索表查询失败时降级为 claimed:false，不影响信号主接口。
    lead_by_url = {}
    try:
        for ld in _fetch_leads():
            if ld.get("状态") in LEAD_ACTIVE_STATUS and ld.get("搜索来源"):
                lead_by_url[ld["搜索来源"].strip()] = ld
    except Exception as e:
        print(f"[signals] 线索认领状态 enrichment 失败（降级为未认领）: {e}")
        lead_by_url = {}
    for it in items:
        ld = lead_by_url.get((it.get("url") or "").strip())
        if ld:
            it["claimed"] = True
            it["claimed_by"] = ld.get("认领人", "")
            it["lead_status"] = ld.get("状态", "")
            it["lead_id"] = ld.get("record_id", "")
        else:
            it["claimed"] = False
            it["claimed_by"] = ""
            it["lead_status"] = ""
            it["lead_id"] = ""

    return {
        "ok": True,
        "items": items,
        "total": total,
        "generated_at": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
        "opp_types": [{"key": k, "label": OPP_LABELS[k], "color": OPP_COLORS[k]}
                      for k in OPP_TYPES],
    }

# ============================================================
# 经营仪表盘 API（真实数据聚合 + AI 经营速览）
# ============================================================
@app.get("/api/dashboard/stats")
async def api_dashboard_stats(request: Request):
    """经营仪表盘聚合统计：信号（总数/今日新增/待认领）、线索
    （跟进中/已转客户/已释放/超期未跟进）、销售漏斗 6 层、层间转化率、
    商机地区分布。需登录（与 /api/leads 一致，Bearer token 或 cookie）。
    飞书线索表不可用时信号侧统计照常返回，线索侧字段为 null。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    denied = _require_role(user_info, MANAGER_ROLES, "仅管理员可查看经营仪表盘")
    if denied:
        return denied
    try:
        from app.dashboard import collect_dashboard_stats, save_daily_snapshot
        stats = collect_dashboard_stats(user_info=user_info)
        # 每次调用落当日快照（覆盖写），供环比与 AI 速览趋势分析
        save_daily_snapshot(stats)
        return stats
    except Exception as e:
        print(f"[dashboard] 统计聚合失败: {e}")
        return JSONResponse({"ok": False, "message": f"经营数据聚合失败：{e}"}, status_code=502)


@app.get("/api/dashboard/ai-brief")
async def api_dashboard_ai_brief(request: Request, refresh: str = "0"):
    """AI 经营速览（SCQA 中文诊断，只基于真实统计数字）。
    结果文件缓存 1 小时；?refresh=1 强制重新生成（刷新按钮）。
    需登录。生成失败返回 502，由前端显示降级文案，不阻塞页面。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    denied = _require_role(user_info, MANAGER_ROLES, "仅管理员可查看经营仪表盘")
    if denied:
        return denied
    try:
        from app.dashboard import get_ai_brief
        return get_ai_brief(force_refresh=(refresh == "1"))
    except Exception as e:
        print(f"[dashboard] AI 速览接口失败: {e}")
        return JSONResponse({"ok": False, "message": "诊断生成中，请稍后刷新"}, status_code=502)


# ============================================================
# 业务表底座 API：客户档案 / 邮件收发 / PI 订单 / 系统配置
# 数据源：飞书多维表格（客户表、订单表复用 + 邮件记录表、系统配置表幂等新建）
# ============================================================

class CustomerUpsertRequest(BaseModel):
    name: Optional[str] = None
    region: Optional[str] = None
    contact: Optional[str] = None
    email: Optional[str] = None
    channel: Optional[str] = None
    products: Optional[str] = None
    grade: Optional[str] = None        # A / B / C / 未分级
    cust_status: Optional[str] = None  # 活跃 / 沉睡
    follow_status: Optional[str] = None  # 初步接触/需求沟通/报价中/已成交/复购中/沉睡
    note: Optional[str] = None
    source_lead: Optional[str] = None


class MailSendRequest(BaseModel):
    to: str = ""
    subject: str = ""
    body: str = ""
    lead_id: str = ""
    customer_id: str = ""
    cc: str = ""


class MailConfirmRequest(BaseModel):
    lead_id: str = ""
    to_addr: str = ""
    subject: str = ""
    body: str = ""


class MailDraftRequest(BaseModel):
    type: str = ""
    lead_id: str = ""
    customer_id: str = ""
    customer_name: str = ""
    country: str = ""
    product_models: Optional[List[str]] = None
    inquiry_text: str = ""
    style_text: str = ""


class MailReplyDraftRequest(BaseModel):
    record_id: str = ""
    confirmed_pi: Optional[Dict[str, Any]] = None
    product_models: Optional[List[str]] = None


class PiDraftRequest(BaseModel):
    customer_name: str = ""
    contact_person: str = ""
    models: Optional[List[str]] = None
    pi_no: str = ""
    invoice_date: str = ""


class PiFileRequest(BaseModel):
    pi_no: str = ""
    invoice_no: str = ""
    customer_name: str = ""
    company: str = ""
    address: str = ""
    contact_person: str = ""
    tel: str = ""
    cell: str = ""
    po_no: str = ""
    invoice_date: str = ""
    shipping_term: str = ""
    payment_terms: str = ""
    deliver_to: str = ""
    deliver_note: str = ""
    delivery_time: str = ""
    ship_via: str = ""
    departure_port: str = ""
    destination_port: str = ""
    beneficiary_bank: Optional[str] = None
    beneficiary_bank_address: Optional[str] = None
    beneficiary_swift: Optional[str] = None
    beneficiary_account: Optional[str] = None
    beneficiary_name: Optional[str] = None
    beneficiary_address: Optional[str] = None
    freight_cost: str = ""
    currency: str = "USD"
    font_size: str = "12"
    subtotal: str = ""
    grand_total: str = ""
    amount: str = ""
    amount_words: str = ""
    lines: Optional[List[Dict[str, Any]]] = None


class MailDeleteRequest(BaseModel):
    record_id: str = ""


class MailLinkRequest(BaseModel):
    record_id: str = ""
    lead_id: str = ""
    customer_id: str = ""


class PiUpsertRequest(BaseModel):
    pi_no: Optional[str] = None
    customer_name: Optional[str] = None
    region: Optional[str] = None
    amount: Optional[str] = None
    currency: Optional[str] = None
    status: Optional[str] = None       # 草稿/已发送/已确认/已成交/已取消
    products: Optional[str] = None
    sales: Optional[str] = None
    customer_id: Optional[str] = None
    note: Optional[str] = None
    created_at: Optional[str] = None
    confirmed: Optional[Any] = None


class ConfigUpdateRequest(BaseModel):
    items: Dict[str, str] = {}


_CUSTOMER_GRADES = ("A", "B", "C", "未分级")
_CUSTOMER_STATUS = ("活跃", "沉睡")
_CUSTOMER_FOLLOW = ("初步接触", "需求沟通", "报价中", "已成交", "复购中", "沉睡")
_CUSTOMER_CHANNELS = ("展会", "社媒", "官网询盘", "老客户介绍", "其他")


def _business_auth(request: Request):
    """鉴权并返回 (user_info, JSONResponse)。失败时后者为 401 响应。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return None, JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    return user_info, None


@app.get("/api/customers")
async def api_customers_list(request: Request):
    """客户档案列表（复用飞书「客户表」，幂等补字段）。需登录。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    try:
        from app import business
        items = business.fetch_customers(force_refresh=True)
        return {"ok": True, "items": items, "total": len(items)}
    except Exception as e:
        print(f"[customers] 列表读取失败: {e}")
        return JSONResponse({"ok": False, "message": f"客户档案读取失败：{e}"}, status_code=502)


@app.post("/api/customers")
async def api_customers_create(req: CustomerUpsertRequest, request: Request):
    """手动新建客户档案。需登录。观察者只读。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    name = (req.name or "").strip()
    if not name:
        return JSONResponse({"ok": False, "message": "客户名称不能为空"}, status_code=400)
    try:
        from app import business
        if req.grade and req.grade not in _CUSTOMER_GRADES:
            return JSONResponse({"ok": False, "message": f"分级仅支持：{'/'.join(_CUSTOMER_GRADES)}"},
                                status_code=400)
        if req.cust_status and req.cust_status not in _CUSTOMER_STATUS:
            return JSONResponse({"ok": False, "message": f"客户状态仅支持：{'/'.join(_CUSTOMER_STATUS)}"},
                                status_code=400)
        if req.follow_status and req.follow_status not in _CUSTOMER_FOLLOW:
            return JSONResponse({"ok": False, "message": "跟进状态仅支持：%s" % "/".join(_CUSTOMER_FOLLOW)},
                                status_code=400)
        if req.channel and req.channel not in _CUSTOMER_CHANNELS:
            return JSONResponse({"ok": False, "message": "来源渠道仅支持：%s" % "/".join(_CUSTOMER_CHANNELS)},
                                status_code=400)
        now_str = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        fields = {
            "客户名称": name,
            "国家/地区": (req.region or "").strip(),
            "联系人": (req.contact or "").strip(),
            "邮箱": (req.email or "").strip(),
            "主营产品": (req.products or "").strip(),
            "备注": (req.note or "").strip(),
            "分级": (req.grade or "未分级"),
            "客户状态": (req.cust_status or "活跃"),
            "创建时间": now_str,
        }
        if req.follow_status:
            fields["跟进状态"] = req.follow_status
        if req.channel:
            fields["来源渠道"] = req.channel
        if req.source_lead:
            fields["来源线索"] = req.source_lead.strip()
        rec = business.create_customer(fields)
        payload = {"ok": True, "customer": rec}
        payload.update(_identify_after_customer_save(user_info))
        return payload
    except Exception as e:
        print(f"[customers] 新建失败: {e}")
        return JSONResponse({"ok": False, "message": f"客户档案创建失败：{e}"}, status_code=502)


@app.put("/api/customers/{record_id}")
async def api_customers_update(record_id: str, req: CustomerUpsertRequest, request: Request):
    """更新客户档案（分级/状态/跟进状态/备注等白名单字段）。需登录。观察者只读。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    try:
        from app import business
        fields = {}
        if req.name is not None:
            v = req.name.strip()
            if v:
                fields["客户名称"] = v
        if req.region is not None:
            fields["国家/地区"] = req.region.strip()
        if req.contact is not None:
            fields["联系人"] = req.contact.strip()
        if req.email is not None:
            fields["邮箱"] = req.email.strip()
        if req.products is not None:
            fields["主营产品"] = req.products.strip()
        if req.note is not None:
            fields["备注"] = req.note.strip()
        if req.grade is not None:
            if req.grade not in _CUSTOMER_GRADES:
                return JSONResponse({"ok": False, "message": f"分级仅支持：{'/'.join(_CUSTOMER_GRADES)}"},
                                    status_code=400)
            fields["分级"] = req.grade
        if req.cust_status is not None:
            if req.cust_status not in _CUSTOMER_STATUS:
                return JSONResponse({"ok": False, "message": f"客户状态仅支持：{'/'.join(_CUSTOMER_STATUS)}"},
                                    status_code=400)
            fields["客户状态"] = req.cust_status
        if req.follow_status is not None:
            if req.follow_status not in _CUSTOMER_FOLLOW:
                return JSONResponse({"ok": False, "message": "跟进状态仅支持：%s" % "/".join(_CUSTOMER_FOLLOW)},
                                    status_code=400)
            fields["跟进状态"] = req.follow_status
        if req.channel is not None:
            if req.channel and req.channel not in _CUSTOMER_CHANNELS:
                return JSONResponse({"ok": False, "message": "来源渠道仅支持：%s" % "/".join(_CUSTOMER_CHANNELS)},
                                    status_code=400)
            fields["来源渠道"] = req.channel
        if not fields:
            return {"ok": True, "message": "无需要更新的内容"}
        business.update_customer(record_id, fields)
        payload = {"ok": True}
        payload.update(_identify_after_customer_save(user_info))
        return payload
    except Exception as e:
        print(f"[customers] 更新失败（{record_id}）: {e}")
        return JSONResponse({"ok": False, "message": f"客户档案更新失败：{e}"}, status_code=502)


def _identify_after_customer_save(user_info) -> dict:
    """保存客户资料后识别一次可见的无关收件。识别失败不回滚已经保存的资料。"""
    try:
        from app import business
        address = str(_login_account(user_info).get("email_address") or "").strip()
        result = business.reidentify_visible_mails(address)
        return {
            "identify_ok": True,
            "linked": int(result.get("linked") or 0),
            "processed": int(result.get("processed") or 0),
        }
    except Exception as e:
        print(f"[mails] 保存后邮件识别失败: {type(e).__name__}")
        return {"identify_ok": False, "linked": 0, "processed": 0}


def _login_account(user_info) -> dict:
    """系统账号表里当前登录人的那一行。与收件同步同一读取路径。"""
    users = _get_users()
    return users.get((user_info or {}).get("username") or "") or {}


def _mail_visible_to_address(mail: dict, address: str) -> bool:
    """本人可见：发件人是绑定邮箱，或收件人邮箱（中英文逗号）里已有这个地址。"""
    from app.mail_address import mail_visible
    mail = mail or {}
    return mail_visible(mail.get("from"), mail.get("to"), address)


@app.get("/api/mails")
async def api_mails_list(request: Request, lead_id: str = ""):
    """邮件记录列表（复用飞书「邮件记录」表）。可按 ?lead_id= 筛选。需登录。
    只返回当前登录人绑定邮箱的往来：未绑定则空列表。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    address = str(_login_account(user_info).get("email_address") or "").strip()
    if not address:
        return {"ok": True, "items": [], "total": 0}
    try:
        from app import business
        items = business.fetch_mails(force_refresh=True, lead_id=lead_id or None)
        items = [m for m in items if _mail_visible_to_address(m, address)]
        items.sort(key=lambda m: m.get("time") or "", reverse=True)
        return {"ok": True, "items": items, "total": len(items)}
    except Exception as e:
        print(f"[mails] 列表读取失败: {e}")
        return JSONResponse({"ok": False, "message": f"邮件记录读取失败：{e}"}, status_code=502)


_MAIL_CC_ADDR_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _parse_mail_cc(raw) -> list:
    """抄送字段：中英文逗号拆开，去掉空白和非法地址。空串与全非法都得到空列表。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        text = ",".join(str(x) for x in raw)
    else:
        text = str(raw)
    text = text.replace("，", ",")
    out = []
    seen = set()
    for part in text.split(","):
        addr = part.strip()
        if not addr or not _MAIL_CC_ADDR_RE.fullmatch(addr):
            continue
        key = addr.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(addr)
    return out


@app.post("/api/mails/send")
async def api_mails_send(req: MailSendRequest, request: Request):
    """SMTP SSL 真实发信并落「邮件记录」。
    邮箱未配置（地址/授权码缺失）返回 503，前端提示去配置中心。需登录。观察者只读。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    to_addr = (req.to or "").strip()
    subject = (req.subject or "").strip()
    body = (req.body or "").strip()
    if not to_addr or not subject or not body:
        return JSONResponse({"ok": False, "message": "收件人、主题、正文均不能为空"}, status_code=400)
    cc_list = _parse_mail_cc(req.cc)
    try:
        from app import business
        lead_id = (req.lead_id or "").strip()
        rec = business.send_email(to_addr, subject, body,
                                  lead_id=lead_id,
                                  customer_id=(req.customer_id or "").strip(),
                                  cc=", ".join(cc_list))
        if lead_id:
            _record_assistant_outreach(lead_id, to_addr, subject, body, rec.get("from") or "")
        return {"ok": True, "mail": rec}
    except business.EmailNotConfigured as e:
        return JSONResponse(
            {"ok": False, "message": str(e), "code": "EMAIL_NOT_CONFIGURED"},
            status_code=503)
    except Exception as e:
        print(f"[mails] 发信失败 -> {to_addr}: {e}")
        return JSONResponse({"ok": False, "message": f"邮件发送失败：{e}"}, status_code=502)


def _draft_outreach_rows(lead_id: str) -> list:
    """只读开发信记录。表不存在时返回空列表，不建表。"""
    lead_id = (lead_id or "").strip()
    if not lead_id or not FEISHU_ATK:
        return []
    resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables?page_size=100")
    tid = ""
    for table in (resp.get("data") or {}).get("items") or []:
        if table.get("name") == EMAILS_TABLE_NAME:
            tid = table.get("table_id") or ""
            break
    if not tid:
        return []
    items = []
    page_token = None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=100"
        if page_token:
            path += f"&page_token={page_token}"
        resp = _feishu_api("GET", path)
        data = resp.get("data") or {}
        for it in data.get("items") or []:
            row = _norm_email_record(it)
            if row.get("lead_record_id") == lead_id:
                items.append(row)
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
    return items


def _published_knowledge_rows():
    """回信只取已通过资料。读取失败时当作没有知识，不阻断草稿。LogoDel 是预置Logo删除标记，不进AI知识。"""
    try:
        from app.knowledge_submissions import published_submissions
        rows = published_submissions(_load_knowledge_rows())
        return [r for r in rows if str(r.get("类型") or "").strip() != "LogoDel"]
    except Exception as exc:
        print(f"[mails] 已通过知识读取失败: {type(exc).__name__}")
        return []


@app.post("/api/mails/draft")
async def api_mails_draft(req: MailDraftRequest, request: Request):
    """按已有资料组装四类邮件草稿。不写飞书，不写邮件记录，不发信。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    from app.mail_draft import DraftError, apply_model_text, lead_access_denied, prepare_draft
    kind = (req.type or "").strip()
    lead_id = (req.lead_id or "").strip()
    if lead_id:
        fields = _load_lead_fields(lead_id)
        if fields is None:
            return JSONResponse({"ok": False, "message": "线索不存在"}, status_code=404)
        is_admin = canonical_role(user_info.get("role")) in MANAGER_ROLES
        if lead_access_denied(
            lead_id=lead_id,
            is_admin=is_admin,
            is_claimer=_is_record_claimer(user_info, fields),
        ):
            return JSONResponse(
                {"ok": False, "message": "仅该线索的认领人或管理员可生成草稿"},
                status_code=403,
            )
    try:
        if kind not in ("inquiry", "development", "followup", "quotation"):
            raise DraftError("邮件类型无效")
        if kind == "inquiry":
            raise DraftError("请从收件箱打开客户邮件，再生成回复草稿")
        from app import business
        products = []
        if req.product_models:
            payload = await api_products_list()
            if isinstance(payload, dict):
                products = payload.get("items") or []
        selected_models = list(req.product_models or [])
        orders = business.fetch_pi() if kind == "quotation" else []
        outreach = _draft_outreach_rows(lead_id) if kind == "followup" and lead_id else []
        sent_mails = business.fetch_mails(lead_id=lead_id) if kind == "followup" and lead_id else []
        loaded = business.get_mail_rules()
        rule_text = ""
        if isinstance(loaded, dict):
            rule_text = str(((loaded.get("rules") or {}).get(kind)) or "")
        plan = prepare_draft(
            draft_type=kind,
            customer_name=req.customer_name or "",
            country=req.country or "",
            product_models=selected_models,
            products=products,
            inquiry_text="",
            style_text=req.style_text or "",
            rule_text=rule_text,
            orders=orders,
            customer_id=req.customer_id or "",
            outreach=outreach,
            mails=sent_mails,
            lead_id=lead_id,
        )
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        base_url = os.getenv("OPENAI_BASE_URL", "").strip().rstrip("/")
        model = os.getenv("TEXT_MODEL", "").strip()
        if not api_key or not base_url or not model:
            raise DraftError("邮件草稿生成失败", 502)
        raw = await asyncio.wait_for(
            asyncio.to_thread(_openai_chat_complete, api_key, base_url, model, plan["prompt"]),
            timeout=60,
        )
        try:
            written = apply_model_text(raw, plan["facts"])
        except DraftError:
            # LLM 输出不可用时退回模板兜底稿（canonical），保服务可用性。
            return {
                "ok": True,
                "subject": plan["canonical_subject"],
                "body": plan["canonical_body"],
                "missing": plan["missing"],
                "facts": plan["facts"],
                "fallback": True,
            }
        return {
            "ok": True,
            "subject": written["subject"],
            "body": written["body"],
            "missing": plan["missing"],
            "facts": plan["facts"],
        }
    except DraftError as exc:
        return JSONResponse({"ok": False, "message": exc.message}, status_code=exc.status)
    except Exception as exc:
        print(f"[mails] 草稿失败: {type(exc).__name__}")
        # 网关超时/网络类故障同样退回模板兜底稿，不再 502 空手而归。
        if kind in ("development", "followup", "quotation"):
            return {
                "ok": True,
                "subject": plan["canonical_subject"],
                "body": plan["canonical_body"],
                "missing": plan["missing"],
                "facts": plan["facts"],
                "fallback": True,
            }
        return JSONResponse({"ok": False, "message": "邮件草稿生成失败"}, status_code=502)


@app.post("/api/mails/reply-draft")
async def api_mails_reply_draft(req: MailReplyDraftRequest, request: Request):
    """对一封已同步的客户来信组装回复草稿。不改邮件状态，不改跟进状态，不发信，不拉 IMAP。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    from app.mail_draft import (
        DraftError, apply_model_text, classify_reply, lead_access_denied,
        prefer_reply_party, prepare_reply_draft,
    )
    record_id = (req.record_id or "").strip()
    if not record_id:
        return JSONResponse({"ok": False, "message": "邮件不存在"}, status_code=404)
    try:
        from app import business
        address = str(_login_account(user_info).get("email_address") or "").strip()
        mail = next(
            (item for item in business.fetch_mails()
             if str(item.get("record_id") or "") == record_id),
            None,
        )
        visible = bool(mail) and str(mail.get("direction") or "").strip() == "收件" \
            and _mail_visible_to_address(mail, address)
        if not visible:
            return JSONResponse({"ok": False, "message": "邮件不存在"}, status_code=404)
        classify_reply(mail)
        lead_id = str(mail.get("lead_id") or "").strip()
        customer_id = str(mail.get("customer_id") or "").strip()
        lead_fields = _load_lead_fields(lead_id) if lead_id else None
        is_admin = canonical_role(user_info.get("role")) in MANAGER_ROLES
        is_claimer = bool(lead_fields) and _is_record_claimer(user_info, lead_fields)
        if lead_access_denied(lead_id=lead_id, is_admin=is_admin, is_claimer=is_claimer):
            return JSONResponse(
                {"ok": False, "message": "仅该线索的认领人或管理员可生成草稿"},
                status_code=403,
            )
        lead_company = _tv(lead_fields.get("公司/机构")).strip() if lead_fields else ""
        lead_country = _tv(lead_fields.get("地区")).strip() if lead_fields else ""
        archived_name = ""
        archived_country = ""
        if customer_id and (not lead_company or not lead_country):
            for cust in business.fetch_customers():
                if str(cust.get("record_id") or "") == customer_id:
                    archived_name = str(cust.get("name") or "").strip()
                    archived_country = str(cust.get("region") or "").strip()
                    break
        party_name, party_country = prefer_reply_party(
            lead_company, lead_country, archived_name, archived_country)
        payload = await api_products_list()
        products = payload.get("items") or [] if isinstance(payload, dict) else []
        loaded = business.get_mail_rules()
        rule_text = ""
        if isinstance(loaded, dict):
            rule_text = str(((loaded.get("rules") or {}).get("inquiry")) or "")
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        base_url = os.getenv("OPENAI_BASE_URL", "").strip().rstrip("/")
        model = os.getenv("TEXT_MODEL", "").strip()
        if not api_key or not base_url or not model:
            raise DraftError("邮件草稿生成失败", 502)
        listed = []
        try:
            letter, _used = classify_reply(mail)
            listed_raw = await asyncio.wait_for(
                asyncio.to_thread(
                    _openai_chat_complete,
                    api_key,
                    base_url,
                    model,
                    "列出这封最新来信正文里客户问到的每一项，每行一项，用简短英文，不要回答；引用的历史邮件、发件人头、签名和落款都不算问题。\n" + letter,
                ),
                timeout=60,
            )
            listed = [line.strip(" -*\t") for line in str(listed_raw or "").splitlines() if line.strip(" -*\t")]
        except Exception as exc:
            print(f"[mails] 问题列出失败: {type(exc).__name__}")
            listed = []
        plan = prepare_reply_draft(
            mail=mail,
            products=products,
            customer_name=party_name,
            country=party_country,
            rule_text=rule_text,
            knowledge=_published_knowledge_rows(),
            confirmed_pi=req.confirmed_pi,
            product_models=list(req.product_models or []),
            listed_questions=listed,
            is_admin=is_admin,
            is_claimer=is_claimer,
        )
        raw = await asyncio.wait_for(
            asyncio.to_thread(_openai_chat_complete, api_key, base_url, model, plan["prompt"]),
            timeout=60,
        )
        try:
            written = apply_model_text(raw, plan["facts"])
        except DraftError:
            # LLM 输出不可用：退回 canonical 模板稿兜底（老 finalize 的兜底语义）。
            written = {"subject": plan["canonical_subject"], "body": plan["canonical_body"]}
        return {
            "ok": True,
            "subject": written["subject"],
            "body": written["body"],
            "missing": plan["missing"],
            "facts": plan["facts"],
            "inquiry_text": plan.get("inquiry_text") or "",
            "asks_quotation": bool(plan.get("asks_quotation")),
            "named_models": plan.get("named_models") or [],
        }
    except DraftError as exc:
        return JSONResponse({"ok": False, "message": exc.message}, status_code=exc.status)
    except Exception as exc:
        print(f"[mails] 回复草稿失败: {type(exc).__name__}")
        return JSONResponse({"ok": False, "message": "邮件草稿生成失败"}, status_code=502)


@app.post("/api/mails/confirm")
async def api_mails_confirm(req: MailConfirmRequest, request: Request):
    """邮箱客户端发出后的手动留痕。不调用发信，只写开发信记录和线索跟进字段。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    lead_id = (req.lead_id or "").strip()
    fields = (_cached_lead_fields(lead_id) or _load_lead_fields(lead_id)) if lead_id else None
    if fields is None:
        return JSONResponse({"ok": False, "message": "线索不存在"}, status_code=404)
    from app.mail_address import outbound_stored_recipient
    ok, reason = _record_assistant_outreach(
        lead_id,
        outbound_stored_recipient(req.to_addr or ""),
        (req.subject or "").strip(),
        req.body or "",
        "邮箱客户端",
        source="邮箱客户端",
        fields=fields,
    )
    if not ok:
        return JSONResponse({"ok": False, "message": reason or "留痕失败，请稍后重试"}, status_code=502)
    return {"ok": True}


@app.post("/api/mails/sync")
async def api_mails_sync(request: Request):
    """IMAP 拉取当前登录人绑定邮箱的近 30 天收件。
    未绑定返回 503，文案为「请先在配置中心绑定邮箱」。需登录。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    try:
        from app import business
        me = _login_account(user_info)
        result = business.sync_inbox(
            me.get("email_address") or "",
            me.get("email_auth_code") or "",
        )
        return {"ok": True, **result}
    except business.EmailNotConfigured as e:
        return JSONResponse(
            {"ok": False, "message": str(e), "code": "EMAIL_NOT_CONFIGURED"},
            status_code=503)
    except Exception as e:
        print(f"[mails] 收件同步失败: {e}")
        return JSONResponse({"ok": False, "message": f"收件同步失败：{e}"}, status_code=502)


@app.post("/api/mails/delete")
async def api_mails_delete(req: MailDeleteRequest, request: Request):
    """删除一封无关邮件。客户邮件和内部邮件不能单封删除。需登录。观察者只读。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    record_id = (req.record_id or "").strip()
    if not record_id:
        return JSONResponse({"ok": False, "message": "缺少记录 id"}, status_code=400)
    try:
        from app import business
        items = business.fetch_mails(force_refresh=True)
        mail = next((item for item in items if str(item.get("record_id") or "") == record_id), None)
        if not mail:
            return JSONResponse({"ok": False, "message": "记录不存在"}, status_code=404)
        business.delete_unrelated_mail(mail)
        return {"ok": True}
    except ValueError as e:
        text = str(e)
        if text == "只能删除无关邮件":
            return JSONResponse({"ok": False, "message": text}, status_code=400)
        return JSONResponse({"ok": False, "message": "记录不存在"}, status_code=404)
    except Exception as e:
        print(f"[mails] 删除失败（{record_id}）: {e}")
        return JSONResponse({"ok": False, "message": f"删除失败：{e}"}, status_code=502)


@app.post("/api/mails/clear")
async def api_mails_clear(request: Request):
    """删除无关邮件：未关联线索、未关联客户、发件人不是 @rhcmed.com。
    范围由服务端查表决定。需登录。观察者只读。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    try:
        from app import business
        deleted = business.clear_unrelated_mails()
        return {"ok": True, "deleted": deleted}
    except Exception as e:
        print(f"[mails] 清除无关邮件失败: {e}")
        return JSONResponse({"ok": False, "message": f"清除失败：{e}"}, status_code=502)


def _mail_by_id(record_id: str):
    from app import business
    record_id = (record_id or "").strip()
    if not record_id:
        return None
    for item in business.fetch_mails(force_refresh=True):
        if str(item.get("record_id") or "") == record_id:
            return item
    return None


@app.post("/api/mails/link")
async def api_mails_link(req: MailLinkRequest, request: Request):
    """把一封无关邮件关联到已有线索或客户档案，并补上这一个发件邮箱。不发信，不改正文。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    try:
        from app import business
        from app.inbox_ops import link_decision
        address = str(_login_account(user_info).get("email_address") or "").strip()
        mail = _mail_by_id(req.record_id)
        leads = _fetch_leads()
        customers = business.fetch_customers(force_refresh=True)
        lead_id = (req.lead_id or "").strip()
        customer_id = (req.customer_id or "").strip()
        lead = next((item for item in leads if str(item.get("record_id") or "") == lead_id), None) if lead_id else None
        customer = next((item for item in customers if str(item.get("record_id") or "") == customer_id), None) if customer_id else None
        if lead_id and lead is None:
            return JSONResponse({"ok": False, "message": "只能关联当前账号有权跟进的记录"}, status_code=403)
        if customer_id and customer is None:
            return JSONResponse({"ok": False, "message": "只能关联当前账号有权跟进的记录"}, status_code=403)
        plan = link_decision(
            mail=mail,
            address=address,
            role=user_info.get("role") or "",
            user_name=_auth_display_name(user_info),
            lead=lead,
            customer=customer,
            leads=leads,
            customers=customers,
        )
        if not plan.get("ok"):
            return JSONResponse(
                {"ok": False, "message": plan.get("message") or "关联失败"},
                status_code=int(plan.get("status") or 400),
            )
        if plan.get("lead_id"):
            if plan.get("email_changed"):
                if not _update_leads_record(plan["lead_id"], {"联系邮箱": plan.get("email_value") or ""}):
                    return JSONResponse({"ok": False, "message": "联系邮箱写入失败"}, status_code=502)
        elif plan.get("email_changed"):
            business.update_customer(plan["customer_id"], {"邮箱": plan.get("email_value") or ""})
        business.update_mail(str(mail.get("record_id") or ""), {
            "关联线索": plan.get("lead_id") or "",
            "关联客户": plan.get("customer_id") or "",
            "状态": plan.get("mail_status") or "已收件",
        })
        if plan.get("mark_reply") and plan.get("lead_id"):
            apply_lead_reply(plan["lead_id"])
        payload = {"ok": True, "lead_id": plan.get("lead_id") or "", "customer_id": plan.get("customer_id") or ""}
        payload.update(_identify_after_customer_save(user_info))
        return payload
    except Exception as e:
        print(f"[mails] 关联客户失败: {e}")
        return JSONResponse({"ok": False, "message": f"关联失败：{e}"}, status_code=502)


@app.post("/api/mails/reidentify")
async def api_mails_reidentify(request: Request):
    """只重新识别当前登录人看得到、并且仍是无关邮件的收件。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    try:
        from app import business
        address = str(_login_account(user_info).get("email_address") or "").strip()
        result = business.reidentify_visible_mails(address)
        return {"ok": True, **result}
    except Exception as e:
        print(f"[mails] 重新识别失败: {e}")
        return JSONResponse({"ok": False, "message": f"重新识别失败：{e}"}, status_code=502)


def _pi_confirmed_text(value) -> str:
    if value in (None, ""):
        return ""
    if isinstance(value, str):
        return value.strip()
    try:
        return json.dumps(value, ensure_ascii=False)
    except Exception:
        return ""


@app.get("/api/pi")
async def api_pi_list(request: Request):
    """PI 订单列表（复用飞书「订单表」，幂等补 PI 字段）。需登录。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    try:
        from app import business
        items = business.fetch_pi(force_refresh=True)
        items.sort(key=lambda p: p.get("created_at") or "", reverse=True)
        return {"ok": True, "items": items, "total": len(items),
                "status_options": list(business.PI_STATUS_OPTIONS)}
    except Exception as e:
        print(f"[pi] 列表读取失败: {e}")
        return JSONResponse({"ok": False, "message": f"PI 列表读取失败：{e}"}, status_code=502)


@app.get("/api/pi/next-no")
async def api_pi_next_no(request: Request):
    """按已保存 PI 生成当月下一个编号。需登录。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    try:
        from app import business
        from app.mail_draft import next_pi_no
        items = business.fetch_pi(force_refresh=True)
        return {"ok": True, "pi_no": next_pi_no([item.get("pi_no") for item in items])}
    except Exception as e:
        print(f"[pi] 编号生成失败: {e}")
        return JSONResponse({"ok": False, "message": f"PI 编号生成失败：{e}"}, status_code=502)


@app.post("/api/pi/draft")
async def api_pi_draft(req: PiDraftRequest, request: Request):
    """按客户和来信点名的型号起草 PI。没有已确认单价时单价和金额留空。不写订单表。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    from app.mail_draft import apply_pi_model, prepare_pi_draft
    payload = await api_products_list()
    products = payload.get("items") or [] if isinstance(payload, dict) else []
    draft = prepare_pi_draft(
        customer_name=req.customer_name or "",
        contact_person=req.contact_person or "",
        models=list(req.models or []),
        products=products,
        knowledge=_published_knowledge_rows(),
        pi_no=req.pi_no or "",
        invoice_date=req.invoice_date or "",
    )
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    base_url = os.getenv("OPENAI_BASE_URL", "").strip().rstrip("/")
    model = os.getenv("TEXT_MODEL", "").strip()
    if api_key and base_url and model:
        prompt = (
            "根据下面的 PI 起草结果输出 JSON。"
            "只允许整理客户名称。"
            "不要编造价格、付款、交期、港口或运费。"
            "没有依据的单价和金额必须留空。\n"
            + json.dumps(draft, ensure_ascii=False)
        )
        try:
            raw = await asyncio.wait_for(
                asyncio.to_thread(_openai_chat_complete, api_key, base_url, model, prompt),
                timeout=60,
            )
            text = str(raw or "").strip()
            if text.startswith("```"):
                text = re.sub(r"^```(?:json)?\s*", "", text)
                text = re.sub(r"\s*```$", "", text)
            parsed = json.loads(text)
            draft = apply_pi_model(draft, parsed if isinstance(parsed, dict) else {})
        except Exception as exc:
            print(f"[pi] 模型起草失败: {type(exc).__name__}")
    return {"ok": True, "draft": draft}


@app.post("/api/pi/file")
async def api_pi_file(req: PiFileRequest, request: Request):
    """按销售确认后的 PI 生成 PDF。不写订单表，不发信。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    from app.mail_draft import render_confirmed_pi_pdf
    from fastapi.responses import Response
    payload = req.dict() if hasattr(req, "dict") else req.model_dump()
    try:
        pdf = render_confirmed_pi_pdf(payload)
    except Exception as e:
        print(f"[pi] PDF 生成失败: {e}")
        return JSONResponse({"ok": False, "message": f"PI 文件生成失败：{e}"}, status_code=500)
    filename = (req.pi_no or req.invoice_no or "PI").strip() or "PI"
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}.pdf"'},
    )


@app.post("/api/pi")
async def api_pi_create(req: PiUpsertRequest, request: Request):
    """新建 PI（落订单表，PI状态=草稿/已发送等）。需登录。观察者只读。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    customer_name = (req.customer_name or "").strip()
    if not customer_name:
        return JSONResponse({"ok": False, "message": "客户名称不能为空"}, status_code=400)
    try:
        from app import business
        if req.status and req.status not in business.PI_STATUS_OPTIONS:
            return JSONResponse({"ok": False,
                                 "message": f"PI状态仅支持：{'/'.join(business.PI_STATUS_OPTIONS)}"},
                                status_code=400)
        now_str = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
        fields = {
            "订单号": (req.pi_no or "").strip() or f"PI-{now_str.replace('-', '')}",
            "客户名称": customer_name,
            "国家/地区": (req.region or "").strip(),
            "订单金额（原币）": (req.amount or "").strip(),
            "币种": (req.currency or "USD").strip(),
            "PI状态": (req.status or "草稿"),
            "产品明细": (req.products or "").strip(),
            "负责销售": (req.sales or user_info.get("name") or user_info.get("username", "")).strip(),
            "备注": (req.note or "").strip(),
            "下单日期": (req.created_at or now_str),
        }
        confirmed_text = _pi_confirmed_text(req.confirmed)
        if confirmed_text:
            fields["PI确认内容"] = confirmed_text
        if req.customer_id:
            fields["关联客户"] = req.customer_id.strip()
        rec = business.create_pi(fields)
        return {"ok": True, "pi": rec}
    except Exception as e:
        print(f"[pi] 新建失败: {e}")
        return JSONResponse({"ok": False, "message": f"PI 创建失败：{e}"}, status_code=502)


@app.put("/api/pi/{record_id}")
async def api_pi_update(record_id: str, req: PiUpsertRequest, request: Request):
    """更新 PI（状态/金额/币种/备注等白名单）。
    PI状态=已成交/已取消时同步写履约「当前状态」，兼容订单分布统计。需登录。观察者只读。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    try:
        from app import business
        fields = {}
        if req.pi_no is not None and req.pi_no.strip():
            fields["订单号"] = req.pi_no.strip()
        if req.customer_name is not None and req.customer_name.strip():
            fields["客户名称"] = req.customer_name.strip()
        if req.region is not None:
            fields["国家/地区"] = req.region.strip()
        if req.amount is not None:
            fields["订单金额（原币）"] = req.amount.strip()
        if req.currency is not None:
            fields["币种"] = req.currency.strip()
        if req.products is not None:
            fields["产品明细"] = req.products.strip()
        if req.note is not None:
            fields["备注"] = req.note.strip()
        if req.confirmed is not None:
            fields["PI确认内容"] = _pi_confirmed_text(req.confirmed)
        if req.created_at is not None and str(req.created_at).strip():
            ms = business._to_epoch_ms(req.created_at)
            if ms:
                fields["下单日期"] = ms
        if req.sales is not None:
            fields["负责销售"] = req.sales.strip()
        if req.status is not None:
            status = req.status.strip()
            if status not in business.PI_STATUS_OPTIONS:
                return JSONResponse({"ok": False,
                                     "message": f"PI状态仅支持：{'/'.join(business.PI_STATUS_OPTIONS)}"},
                                    status_code=400)
            fields["PI状态"] = status
            if status in ("已成交", "已取消"):
                fields["当前状态"] = status
        if not fields:
            return {"ok": True, "message": "无需要更新的内容"}
        business.update_pi(record_id, fields)
        return {"ok": True}
    except Exception as e:
        print(f"[pi] 更新失败（{record_id}）: {e}")
        return JSONResponse({"ok": False, "message": f"PI 更新失败：{e}"}, status_code=502)


@app.delete("/api/pi/{record_id}")
async def api_pi_delete(record_id: str, request: Request):
    """删除一份 PI 草稿。需登录。观察者只读。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    record_id = (record_id or "").strip()
    if not record_id:
        return JSONResponse({"ok": False, "message": "缺少记录 id"}, status_code=400)
    try:
        from app import business
        items = business.fetch_pi(force_refresh=True)
        item = next((row for row in items if str(row.get("record_id") or "") == record_id), None)
        if not item:
            return JSONResponse({"ok": False, "message": "记录不存在"}, status_code=404)
        if str(item.get("status") or "草稿") != "草稿":
            return JSONResponse({"ok": False, "message": "只能删除草稿"}, status_code=400)
        business.delete_pi(record_id)
        return {"ok": True}
    except ValueError as e:
        return JSONResponse({"ok": False, "message": str(e) or "记录不存在"}, status_code=404)
    except Exception as e:
        print(f"[pi] 删除失败（{record_id}）: {e}")
        return JSONResponse({"ok": False, "message": f"PI 删除失败：{e}"}, status_code=502)


@app.get("/api/settings/switches")
async def api_runtime_switches(request: Request):
    """运行开关。配置表有值时优先于同名环境变量。需登录。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    try:
        from app import business
        items = {}
        for key in business.SWITCH_CONFIG_KEYS:
            items[key] = business.switch_state(key)
        return {"ok": True, "switches": items, "is_admin": canonical_role(user_info.get("role")) in MANAGER_ROLES}
    except Exception as e:
        print(f"[config] 运行开关读取失败: {e}")
        return JSONResponse({"ok": False, "message": f"运行开关读取失败：{e}"}, status_code=502)


@app.get("/api/settings/mail-rules")
async def api_mail_rules_get(request: Request):
    """邮件内容生成规则。配置表缺键时返回默认文案且 stored 为假。需登录。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    try:
        from app import business
        loaded = business.get_mail_rules()
        return {"ok": True, "rules": loaded["rules"], "stored": loaded["stored"],
                "is_admin": canonical_role(user_info.get("role")) in MANAGER_ROLES}
    except Exception as e:
        print(f"[config] 邮件内容生成规则读取失败: {e}")
        return JSONResponse({"ok": False, "message": f"邮件内容生成规则读取失败：{e}"}, status_code=502)


class MailRulesRequest(BaseModel):
    rules: Dict[str, str] = {}

# ============================================================
# 主数据管理：产品分类 / 市场 / 通用字典（单一数据源）
# ============================================================

def _master_data_actor(request: Request):
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return None, JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    return user_info, None


@app.get("/api/master-data")
async def api_master_data_get(request: Request):
    """主数据统一读取。需登录。飞书不可用时降级兜底并标记 degraded。"""
    user_info, err = _master_data_actor(request)
    if err:
        return err
    try:
        from app import master_data as md
        snap = md.snapshot()
        return {"ok": True, **snap}
    except Exception as e:
        print(f"[master-data] 读取失败: {e}")
        return JSONResponse({"ok": False, "message": f"主数据读取失败：{e}"}, status_code=502)


class MasterDataRowRequest(BaseModel):
    fields: Dict[str, str] = {}


_MD_TABLE_META = {
    "categories": ("主数据_产品分类", ("一级分类", "二级类型", "英文名称", "排序", "启用")),
    "markets": ("主数据_市场", ("市场代码", "市场名称", "语种", "币种", "状态", "排序", "启用")),
    "dicts": ("主数据_字典", ("字典类型", "值代码", "值名称", "英文名称", "排序", "启用", "备注")),
}


@app.post("/api/master-data/{kind}")
async def api_master_data_create(kind: str, req: MasterDataRowRequest, request: Request):
    """新增主数据行。仅系统管理员。"""
    user_info, err = _master_data_actor(request)
    if err:
        return err
    denied = _require_role(user_info, ("sysadmin",), "仅系统管理员可维护主数据")
    if denied:
        return denied
    if kind not in _MD_TABLE_META:
        return JSONResponse({"ok": False, "message": "未知主数据类型"}, status_code=404)
    from app import master_data as md
    table_name, cols = _MD_TABLE_META[kind]
    tid = md._ensure_named_table(table_name, dict(md.TABLES)[table_name])
    payload = {c: str(req.fields.get(c) or "").strip() for c in cols}
    if not any(payload.values()):
        return JSONResponse({"ok": False, "message": "至少填写一个字段"}, status_code=422)
    try:
        rows = md._fetch_rows(tid, cols)
        def _num(r):
            try:
                return int(float(r.get("排序") or 0))
            except (TypeError, ValueError):
                return 0
        if not str(payload.get("排序") or "").strip():
            if kind == "categories":
                primary = payload.get("一级分类") or ""
                sub = payload.get("二级类型") or ""
                if not sub:
                    nums = [_num(r) for r in rows if not r.get("二级类型")]
                else:
                    nums = [_num(r) for r in rows if r.get("一级分类") == primary and r.get("二级类型")]
            else:
                nums = [_num(r) for r in rows]
            payload["排序"] = str((max(nums) if nums else 0) + 1)
        if kind == "categories":
            primary = payload.get("一级分类") or ""
            sub = payload.get("二级类型") or ""
            if not sub:
                if any(str(r.get("一级分类") or "").strip() == primary for r in rows):
                    return JSONResponse({"ok": False, "message": f"一级分类「{primary}」已存在"}, status_code=422)
            else:
                if any(str(r.get("二级类型") or "").strip() == sub for r in rows):
                    return JSONResponse({"ok": False, "message": f"二级分类「{sub}」已存在"}, status_code=422)
        md._feishu_api("POST", f"/bitable/v1/apps/{md._atk}/tables/{tid}/records", {"fields": payload})
        md.invalidate()
        md.refresh_market_runtime()
        return {"ok": True}
    except Exception as e:
        print(f"[master-data] 新增失败: {e}")
        return JSONResponse({"ok": False, "message": f"新增失败：{e}"}, status_code=502)


@app.put("/api/master-data/{kind}/{record_id}")
async def api_master_data_update(kind: str, record_id: str, req: MasterDataRowRequest, request: Request):
    """修改主数据行。仅系统管理员。"""
    user_info, err = _master_data_actor(request)
    if err:
        return err
    denied = _require_role(user_info, ("sysadmin",), "仅系统管理员可维护主数据")
    if denied:
        return denied
    if kind not in _MD_TABLE_META:
        return JSONResponse({"ok": False, "message": "未知主数据类型"}, status_code=404)
    from app import master_data as md
    table_name, cols = _MD_TABLE_META[kind]
    tid = md._ensure_named_table(table_name, dict(md.TABLES)[table_name])
    payload = {c: str(req.fields.get(c) or "").strip() for c in cols if c in req.fields}
    if not payload:
        return JSONResponse({"ok": False, "message": "没有可更新字段"}, status_code=422)
    try:
        if kind == "categories" and str(payload.get("一级分类") or "").strip():
            rows = md._fetch_rows(tid, cols)
            cur = next((r for r in rows if r.get("record_id") == record_id), None)
            if cur:
                was_primary = not cur.get("二级类型")
                old_name = str(cur.get("一级分类") or "").strip()
                new_name = str(payload.get("一级分类") or "").strip()
                if was_primary and new_name and new_name != old_name:
                    for r in rows:
                        if str(r.get("一级分类") or "").strip() != old_name or r.get("record_id") == record_id:
                            continue
                        md._feishu_api("PUT", f"/bitable/v1/apps/{md._atk}/tables/{tid}/records/{r.get('record_id')}",
                                      {"fields": {"一级分类": new_name}})
        md._feishu_api("PUT", f"/bitable/v1/apps/{md._atk}/tables/{tid}/records/{record_id}", {"fields": payload})
        md.invalidate()
        md.refresh_market_runtime()
        return {"ok": True}
    except Exception as e:
        print(f"[master-data] 修改失败: {e}")
        return JSONResponse({"ok": False, "message": f"修改失败：{e}"}, status_code=502)


@app.delete("/api/master-data/{kind}/{record_id}")
async def api_master_data_delete(kind: str, record_id: str, request: Request):
    """删除主数据行。仅系统管理员。"""
    user_info, err = _master_data_actor(request)
    if err:
        return err
    denied = _require_role(user_info, ("sysadmin",), "仅系统管理员可维护主数据")
    if denied:
        return denied
    if kind not in _MD_TABLE_META:
        return JSONResponse({"ok": False, "message": "未知主数据类型"}, status_code=404)
    from app import master_data as md
    table_name, _cols = _MD_TABLE_META[kind]
    tid = md._ensure_named_table(table_name, dict(md.TABLES)[table_name])
    try:
        md._feishu_api("DELETE", f"/bitable/v1/apps/{md._atk}/tables/{tid}/records/{record_id}")
        md.invalidate()
        md.refresh_market_runtime()
        return {"ok": True}
    except Exception as e:
        print(f"[master-data] 删除失败: {e}")
        return JSONResponse({"ok": False, "message": f"删除失败：{e}"}, status_code=502)




@app.put("/api/settings/mail-rules")
async def api_mail_rules_put(req: MailRulesRequest, request: Request):
    """写入邮件内容生成规则。仅管理员。空段回退默认文案。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    if canonical_role(user_info.get("role")) not in MANAGER_ROLES:
        return JSONResponse({"ok": False, "message": "仅管理员可修改系统配置"}, status_code=403)
    try:
        from app import business
        saved = business.save_mail_rules(req.rules or {})
        return {"ok": True, "rules": saved}
    except Exception as e:
        print(f"[config] 邮件内容生成规则保存失败: {e}")
        return JSONResponse({"ok": False, "message": f"邮件内容生成规则保存失败：{e}"}, status_code=502)


@app.get("/api/settings/followup")
async def api_followup_settings(request: Request):
    """跟进规则四个阈值。缺键时补上初始值。非法存储值在读取时回退默认。需登录。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    try:
        from app import business
        business.ensure_followup_config_keys()
        settings = business.get_followup_settings()
        return {"ok": True, "settings": settings}
    except Exception as e:
        print(f"[follow] 读取跟进规则失败: {e}")
        return JSONResponse({"ok": False, "message": f"跟进规则读取失败：{e}"}, status_code=502)


class MyMailboxRequest(BaseModel):
    email_address: str = ""
    email_auth_code: str = ""


@app.put("/api/settings/my-mailbox")
async def api_my_mailbox(req: MyMailboxRequest, request: Request):
    """当前登录人读写自己的邮箱绑定。三档都可以。空地址表示解除绑定。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    username = user_info.get("username") or ""
    users = _get_users(force_refresh=True)
    me = users.get(username)
    if not me or not me.get("_record_id"):
        return JSONResponse(
            {"ok": False, "message": "当前账号不在系统账号表中，无法绑定邮箱"},
            status_code=400)
    address = (req.email_address or "").strip()
    stored = str(me.get("email_auth_code") or "").strip()
    if not address:
        fields = {"email_address": "", "email_auth_code": ""}
    else:
        code = stored if _mailbox_code_kept(req.email_auth_code, stored) else (req.email_auth_code or "").strip()
        if not code:
            return JSONResponse({"ok": False, "message": "请填写邮箱授权码"}, status_code=400)
        fields = {"email_address": address, "email_auth_code": code}
    try:
        tid = _ensure_account_table()
        _feishu_api(
            "PUT",
            f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{me['_record_id']}",
            {"fields": fields})
        _invalidate_users_cache()
    except Exception as e:
        print(f"[mailbox] 保存邮箱绑定失败: {e}")
        return JSONResponse({"ok": False, "message": f"邮箱绑定保存失败：{e}"}, status_code=502)
    fresh = _get_users().get(username) or {}
    return {"ok": True, "user": _public_user(username, fresh)}


@app.get("/api/settings/mail-servers")
async def api_mail_servers(request: Request):
    """全局 SMTP/IMAP 四参数。仅系统管理员。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    denied = _require_role(user_info, ("sysadmin",), "仅系统管理员可查看服务器参数")
    if denied:
        return denied
    try:
        from app import business
        return {"ok": True, "servers": business.get_mail_server_settings()}
    except Exception as e:
        print(f"[mailbox] 读取服务器参数失败: {e}")
        return JSONResponse({"ok": False, "message": f"服务器参数读取失败：{e}"}, status_code=502)


@app.get("/api/settings/mailbox-bindings")
async def api_mailbox_bindings(request: Request):
    """全员绑定状态。只含用户名、角色、是否已绑，不含邮箱和授权码。仅系统管理员。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    denied = _require_role(user_info, ("sysadmin",), "仅系统管理员可查看邮箱绑定状态")
    if denied:
        return denied
    try:
        users = _get_users(force_refresh=True)
    except Exception as e:
        print(f"[mailbox] 读取绑定状态失败: {e}")
        return JSONResponse({"ok": False, "message": f"绑定状态读取失败：{e}"}, status_code=502)
    items = []
    for uname, u in users.items():
        address = str(u.get("email_address") or "").strip()
        code = str(u.get("email_auth_code") or "").strip()
        items.append({
            "username": uname,
            "role": u.get("role") or "sales",
            "bound": bool(address and code),
        })
    items.sort(key=lambda item: item["username"].lower())
    return {"ok": True, "items": items}


@app.get("/api/config")
async def api_config_get(request: Request):
    """系统配置读取。登录即可。系统管理员看全部（个人邮箱凭证仍不下发）；
    管理员和业务员只看 SMTP/IMAP 四个服务器参数。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    try:
        from app import business
        role = canonical_role(user_info.get("role"))
        if role == "sysadmin":
            cfg = business.get_config(include_sensitive=True)
        else:
            full = business.get_config(include_sensitive=False)
            cfg = {key: full.get(key, "") for key in business.MAIL_SERVER_KEYS}
        cfg["is_admin"] = role in MANAGER_ROLES
        return {"ok": True, "config": cfg}
    except Exception as e:
        print(f"[config] 读取失败: {e}")
        return JSONResponse({"ok": False, "message": f"配置读取失败：{e}"}, status_code=502)


@app.put("/api/config")
async def api_config_update(req: ConfigUpdateRequest, request: Request):
    """系统配置写入（管理员）。服务器四参数仅系统管理员；全局邮箱两键不再写入。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    if canonical_role(user_info.get("role")) not in MANAGER_ROLES:
        return JSONResponse({"ok": False, "message": "仅管理员可修改系统配置"}, status_code=403)
    try:
        from app import business
        items = req.items or {}
        touched_server = any(
            (k or "").strip() in business.MAIL_SERVER_KEYS for k in items)
        if touched_server and canonical_role(user_info.get("role")) != "sysadmin":
            return JSONResponse(
                {"ok": False, "message": "仅系统管理员可修改服务器参数"},
                status_code=403)
        # 读取现有明文配置：授权码为掩码/空时保留原值，避免被 ******** 覆盖
        existing = business.get_config(include_sensitive=True)
        saved = []
        fallback = []
        for k, v in items.items():
            k = (k or "").strip()
            if not k or k in business.FROZEN_MAILBOX_KEYS:
                continue
            v = v if isinstance(v, str) else str(v)
            if k in business.SENSITIVE_CONFIG_KEYS and (not v or v == "********"):
                if existing.get(k):
                    continue  # 保留已存授权码
            if k in business.FOLLOWUP_CONFIG_DEFAULTS:
                stored, fell_back = business.coerce_followup_value(k, v)
                business.set_config_kv(k, stored)
                saved.append(k)
                if fell_back:
                    fallback.append(k)
                continue
            business.set_config_kv(k, v.strip())
            saved.append(k)
        return {"ok": True, "saved": saved, "fallback": fallback}
    except Exception as e:
        print(f"[config] 写入失败: {e}")
        return JSONResponse({"ok": False, "message": f"配置保存失败：{e}"}, status_code=502)


try:
    from app import insights_store
    insights_store.start_scheduler()
except Exception as _e:
    print(f"[insights] 模块初始化失败: {_e}")

# ============================================================
# 主动获客搜索引擎（POST /api/leads/search）
# 用 DuckDuckGo 搜索潜在客户（进口商/经销商/动物医院），
# 去重已有线索，自动质量评级（A/B/C），搜索完自动推送消息通知。
# ============================================================
_SEARCH_PRODUCTS = [
    "veterinary anesthesia machine",
    "vet ventilator",
    "veterinary injection pump",
    "veterinary patient monitor",
    "veterinary surgical equipment",
    "animal hospital equipment",
]
_SEARCH_COUNTRIES = {
    # 南美
    "Brazil": "南美", "Argentina": "南美", "Colombia": "南美", "Chile": "南美",
    # 非洲
    "Nigeria": "非洲", "Kenya": "非洲", "South Africa": "非洲", "Egypt": "非洲",
    "Ghana": "非洲", "Tanzania": "非洲",
    # 欧洲
    "Germany": "欧洲", "France": "欧洲", "UK": "欧洲", "Spain": "欧洲",
    "Italy": "欧洲", "Netherlands": "欧洲",
    # 东欧（2026-09 分布校准轮换补充）
    "Poland": "东欧", "Romania": "东欧", "Czech Republic": "东欧",
    "Hungary": "东欧", "Ukraine": "东欧",
    # 东南亚
    "Thailand": "东南亚", "Vietnam": "东南亚", "Philippines": "东南亚",
    "Indonesia": "东南亚", "Malaysia": "东南亚", "Myanmar": "东南亚",
    # 中东。国名用英文 Turkey。大区值仍供搜索识别和国家词表使用，不再拼进地区字段。
    "Turkey": "中东",
}

# ============================================================
# 市场优先级映射（IT 2026-09-20：评分维度解耦）
# P0：核心目标市场（4 大区 23 国）
# P1：成熟市场（澳新加美日韩 + 中东富裕国）
# P2：其他市场
# ============================================================
_MARKET_PRIORITY_P0 = {
    # 非洲（10）
    "South Africa", "Kenya", "Tanzania", "Ghana", "Nigeria",
    "Egypt", "Ethiopia", "Uganda", "Morocco", "Senegal",
    # 东南亚（6）
    "Thailand", "Vietnam", "Indonesia", "Philippines", "Malaysia", "Myanmar",
    # 欧洲（7）
    "Germany", "France", "United Kingdom", "Spain", "Italy", "Poland", "Netherlands",
    # 南美（4）
    "Brazil", "Argentina", "Colombia", "Chile",
}
_MARKET_PRIORITY_P1 = {
    # 大洋洲
    "Australia", "New Zealand",
    # 北美
    "Canada", "United States",
    # 东亚
    "Japan", "South Korea",
    # 中东
    "United Arab Emirates", "Saudi Arabia", "Turkey",
    "Qatar", "Kuwait", "Oman",
}


def _get_market_priority(country: str) -> str:
    """根据国家名称返回市场优先级 P0 / P1 / P2 / 待识别。
    country 可以是英文国家名（如 'South Africa'）或中文区域-国家格式（如 '非洲 - South Africa'）。"""
    if not country:
        return "待识别"
    # 处理 "区域 - 国家" 格式
    c = country.strip()
    if " - " in c:
        c = c.split(" - ", 1)[1].strip()
    # 未知/空值归为待识别
    if not c or c in ("未知", "unknown", ""):
        return "待识别"
    # 标准化别名
    aliases = {
        "UK": "United Kingdom", "USA": "United States", "US": "United States",
        "UAE": "United Arab Emirates", "South Korea": "South Korea", "Korea": "South Korea",
    }
    c = aliases.get(c, c)
    if c in _MARKET_PRIORITY_P0:
        return "P0"
    if c in _MARKET_PRIORITY_P1:
        return "P1"
    return "P2"


_RHC_PRODUCTS = [
    "RHC-V500 兽用麻醉机", "RHC-V300 兽用呼吸机",
    "RHC-IP600 兽用注射泵", "RHC-PM800 兽用监护仪",
    "RHC-SE200 兽用手术设备", "RHC-AH 动物医院整体方案",
]

# ===== 精准搜索：行业关键词组合（site: 语法对行业网站无效，改回通用搜索+精准词） =====
# 策略：用高意图搜索词（含 importer/distributor/hospital/clinic）+ 目标市场
# site: 仅保留 B2B 平台（MedicalExpo/Kompass 的搜索结果本身就是公司列表）

_TARGET_SITES = []  # B2B平台 site: 搜索结果多为产品/目录页而非真实公司，已弃用

_search_results_cache = {"data": None, "ts": 0.0}
_SEARCH_CACHE_TTL = 30  # 搜索结果30秒缓存
# P2：每类丢弃原因落「搜索丢弃日志」时最多保留的样本条数（控制写库量）
_DROP_SAMPLE_PER_REASON = 5
_DROP_LOG_TABLE_NAME = "搜索丢弃日志"
# 丢弃原因英文键 → 中文标签（落「搜索丢弃日志」用人读标签）
_DROP_LABELS = {
    "gov": "政府/教育/官方贸易页", "seller": "卖家货架/经销栏目页",
    "platform": "B2B/电商撮合平台", "secondhand": "二手/翻新设备",
    "manufacturer": "工厂/制造商卖家", "non_company": "非公司主体页",
    "dirty": "脏公司名/搜索词短语",
}
# 丢弃原因 → 精确规则名（落「搜索丢弃日志」rule_name，便于误杀时定位具体规则）
_DROP_RULE_NAMES = {
    "gov": "rule_gov_edu_url",
    "seller": "rule_seller_or_section_url",
    "platform": "rule_platform_title",
    "secondhand": "rule_secondhand_result",
    "manufacturer": "rule_manufacturer_title",
    "non_company": "rule_non_company_title",
    "dirty": "rule_dirty_company_name",
}
_drop_log_table_id = None


def _ensure_drop_log_table():
    """确保飞书存在「搜索丢弃日志」表（P2：丢弃明细可追溯），返回 table_id。懒加载单例。"""
    global _drop_log_table_id
    if _drop_log_table_id:
        return _drop_log_table_id
    if not FEISHU_ATK:
        raise RuntimeError("FEISHU_APP_TOKEN 未配置")
    resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables?page_size=100")
    for t in resp.get("data", {}).get("items", []):
        if t.get("name") == _DROP_LOG_TABLE_NAME:
            _drop_log_table_id = t.get("table_id")
            return _drop_log_table_id
    fields = [
        {"field_name": "标题", "type": 1},    # 文本（主字段）
        {"field_name": "丢弃原因", "type": 1},
        {"field_name": "规则名", "type": 1},   # 精确规则名，如 rule_secondhand_title
        {"field_name": "本轮挡掉总数", "type": 1},  # 该轮该原因挡掉的总数（不止样本5条）
        {"field_name": "链接", "type": 1},
        {"field_name": "命中搜索词", "type": 1},
        {"field_name": "轮次", "type": 1},
        {"field_name": "记录时间", "type": 1},
    ]
    resp = _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables",
                       {"table": {"name": _DROP_LOG_TABLE_NAME,
                                  "default_view_name": "丢弃明细",
                                  "fields": fields}})
    _drop_log_table_id = resp.get("data", {}).get("table_id")
    if not _drop_log_table_id:
        raise RuntimeError(f"创建「{_DROP_LOG_TABLE_NAME}」表失败: {resp}")
    print(f"[leads] 已创建飞书表「{_DROP_LOG_TABLE_NAME}」: {_drop_log_table_id}")
    return _drop_log_table_id


def _persist_drop_logs(search_diag: dict, round_id: int):
    """P2：把本轮丢弃样本批量写入飞书「搜索丢弃日志」。best-effort，任何异常只记录不影响主流程。"""
    try:
        samples = (search_diag or {}).get("drop_samples") or {}
        if not samples:
            return 0
        tid = _ensure_drop_log_table()
        now_iso = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        # 各原因本轮挡掉总数（与 stats 同口径），写进每条样本行，便于直接汇总
        _count_keys = {
            "gov": "gov_dropped", "seller": "seller_dropped", "platform": "platform_dropped",
            "secondhand": "secondhand_dropped", "manufacturer": "manufacturer_dropped",
            "non_company": "non_company_dropped", "dirty": "dirty_dropped",
        }
        records = []
        for reason_key, items in samples.items():
            label = _DROP_LABELS.get(reason_key, reason_key)
            rule_name = _DROP_RULE_NAMES.get(reason_key, reason_key)
            total_n = search_diag.get(_count_keys.get(reason_key, ""), len(items))
            for it in items[:_DROP_SAMPLE_PER_REASON]:
                records.append({"fields": {
                    "标题": (it.get("title") or "(无标题)")[:200],
                    "丢弃原因": label,
                    "规则名": rule_name,
                    "本轮挡掉总数": str(total_n),
                    "链接": (it.get("url") or "")[:500],
                    "命中搜索词": (it.get("query") or "")[:200],
                    "轮次": str(round_id),
                    "记录时间": now_iso,
                }})
        if not records:
            return 0
        # 飞书批量建记录上限 500/次，这里每类最多5条×7类≤35，单次足够
        _feishu_api("POST",
                    f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/batch_create",
                    {"records": records})
        print(f"[leads] 第{round_id}轮丢弃明细落盘 {len(records)} 条 → 「{_DROP_LOG_TABLE_NAME}」")
        return len(records)
    except Exception as de:
        print(f"[leads] 丢弃明细落盘失败（不影响搜索）: {de}")
        return 0


_SEARCH_ROUND_CAP = 50
# 槽位造词替换原来的 role_combo。这三组手写词仍进同一轮，和槽位词共用 25 条上限。
# native 是现键名；animal 保留兜底旧 yaml。markets.py 会把 legacy animal 合并进
# native，此处两组都收，避免 yaml 改键后手写词漏搜（曾漏 5 条土语词）。
_RETAINED_TERM_GROUPS = ("english", "competitor_model", "native", "animal")


def _planned_search_terms(market_code=None):
    """本轮最多 50 条。未指定市场时只读土耳其文件。不使用 role_combo。"""
    from app.judge.markets import planned_search_terms
    return planned_search_terms(
        market_code, cap=10**9, groups=_RETAINED_TERM_GROUPS)


# ===== 词条轮换指针 =====
# 词池 > 本轮上限时（如 TR 87 > 50），按稳定顺序轮转取词：本轮跑过的词排到队尾，
# 两轮扫满全池；替代原 random.shuffle 瞎扫。指针持久化到 data/search_rotation.json
# （Railway 临时磁盘，重启即从随机位重新开始，可接受）。
_SEARCH_ROTATION_FILE = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "search_rotation.json")
_search_rotation_lock = threading.Lock()


def _load_search_rotation() -> dict:
    try:
        with open(_SEARCH_ROTATION_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_search_rotation(state: dict) -> None:
    try:
        os.makedirs(os.path.dirname(_SEARCH_ROTATION_FILE), exist_ok=True)
        with open(_SEARCH_ROTATION_FILE, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False)
    except Exception:
        pass


def _market_search_terms(market_code=None, cap: Optional[int] = None):
    """本轮搜索词正文，最多 cap 或 _SEARCH_ROUND_CAP 条（词池不足时全量）。
    cap 即管理员词量设置：指针按实际取词数前移，保证小词量轮也不漏扫。

    全池统一轮换（替代原随机洗牌瞎扫）：
    1. 手写词（english/competitor_model/native）在前、slot 组合词在后，
       各组内按稳定顺序排列（markets.py 规划时有 random.shuffle，跨调用
       顺序不稳定，必须先固化基线）；
    2. 从轮换指针处开窗取 cap 条，跑过的词自然轮空；
    3. 指针前移真正消费的词数——池 87 上限 50 时，两轮扫满全池且
       轮内零重复（第1轮 0-49，第2轮 50-86+回绕 0-12，第3轮回绕起点）。
    """
    full = _planned_search_terms(market_code)
    cap_eff = max(1, min(int(cap or 0) or _SEARCH_ROUND_CAP, _SEARCH_ROUND_CAP))
    if len(full) <= cap_eff:
        return [t for _s, t in full]
    handwritten = sorted((t for s, t in full if s != "slot"), key=str.casefold)
    slots = sorted((t for s, t in full if s == "slot"), key=str.casefold)
    pool = handwritten + slots  # 手写词在前：池头优先人工验证词
    mkey = str(market_code or "TR")
    with _search_rotation_lock:
        state = _load_search_rotation()
        offset = int((state.get(mkey) or {}).get("offset") or 0)
        if not (0 <= offset < len(pool)):
            offset = 0
        take_n = min(cap_eff, len(pool))
        window = [pool[(offset + i) % len(pool)] for i in range(take_n)]
        offset = (offset + take_n) % len(pool)
        state[mkey] = {"offset": offset, "pool_total": len(pool),
                       "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        _save_search_rotation(state)
    return window


def _build_search_queries(custom_queries: Optional[list] = None, market_code=None,
                          cap: Optional[int] = None):
    """构建搜索词列表。默认按词池轮换取词；custom_queries 非空时直接用管理员给的原始词。
    cap（管理员词量设置）透传给轮换窗口。两种都统一追加负词。"""
    # 统一追加：头部竞品 -site: 排除 + 二手/翻新精确短语排除
    _neg_suffix = f"{_COMPETITOR_SITE_SUFFIX} {_SECONDHAND_SUFFIX}"
    if custom_queries:
        return [f"{q} {_neg_suffix}" for q in custom_queries if str(q).strip()]
    return [f"{term} {_neg_suffix}" for term in _market_search_terms(market_code, cap=cap)]


# 主动获客抓取层诊断（最近一次搜索各引擎真实状态），供API返显到界面
_lead_search_diag = {"engine_status": {}, "last_ok_engine": "", "ts": 0.0}
# 当前搜索任务的日志。搜索函数往里追加每个词，任务结束时补新写入和汇总。
_search_task_log = None
_search_task_started_at = None
_search_task_t0 = None
_search_in_progress = False  # 搜索并发锁：防止两次搜索互相干扰
# 轮次代号：每次启动搜索自增。旧轮次的后台线程（评分/补搜）若仍在跑，
# 只能更新飞书，不得再覆盖全局 _lead_search_job / 锁，
# 防止"新轮已开始、旧线程把 stats/结果串台写回"。
_search_round = 0

# 异步搜索任务状态：POST 立即启动后台线程并返回，前端轮询 /status 直到 finished/error。
# 这样全网搜索（Brave 1QPS，常 60s+）不会被平台网关按长请求掐断。
_lead_search_job = {
    "running": False,       # 后台线程是否仍在执行（含评分+补搜）
    "searching": False,     # 是否仍在"全网搜索"阶段（评分/补搜阶段为 False）
    "status": "idle",       # idle / running / finished / error
    "phase": "",            # 人读进度文案
    "done_queries": 0,
    "total_queries": 0,
    "result": None,         # 完成后的响应载荷（items/stats/empty_reason/diag）
    "error": "",
    "ts": 0.0,
}


# ===== Brave 熔断（搜索已改走 SerpAPI，这里不再触发；表和状态接口保留）=====
class BraveBillingError(Exception):
    """401/402：欠费/未授权，直接终止本轮、熔断，不重试。"""


class BraveRateLimitError(Exception):
    """429：限流，单条退避重试1次；持续则熔断本轮。"""


class BraveCircuitOpenError(Exception):
    """熔断已打开，本次直接跳过 Brave（区别于本次请求刚触发的欠费/限流）。"""


# 内存熔断态（重启清空；充值后调 reset 端点即可恢复）
_brave_breaker = {
    "open": False,          # 是否熔断中
    "reason": "",           # billing / rate_limited
    "tripped_at": "",       # 最近一次熔断时间
    "last_status": None,    # 最近一次 HTTP 状态码
    "remaining": None,      # Brave 返回的剩余额度（若响应头带）
    "trip_count": 0,        # 本进程累计熔断次数
}
# 免费引擎回退的硬上限（熔断/限流触发时）：最多若干 query、总耗时封顶
_FREE_FALLBACK_MAX_QUERIES = 3
_FREE_FALLBACK_BUDGET_SEC = 30.0
_BRAVE_TRIP_LOG_TABLE_NAME = "Brave熔断日志"


def _trip_brave_breaker(reason: str, status=None, remaining=None, persist=True):
    """熔断置位 + 打印告警 + 落盘一条熔断日志。reason: billing/rate_limited。"""
    now_iso = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    _brave_breaker.update({
        "open": True, "reason": reason, "tripped_at": now_iso,
        "last_status": status, "remaining": remaining,
        "trip_count": _brave_breaker["trip_count"] + 1,
    })
    print(f"[brave-circuit] ⚠️ 熔断 reason={reason} http={status} "
          f"剩余额度={remaining} 时间={now_iso} 第{_brave_breaker['trip_count']}次")
    if persist:
        try:
            _persist_brave_trip(reason, status, remaining, now_iso)
        except Exception as e:
            print(f"[brave-circuit] 熔断日志落盘失败: {e}")


def reset_brave_breaker():
    _brave_breaker.update({"open": False, "reason": "", "last_status": None, "remaining": None})
    print("[brave-circuit] 熔断已人工复位")


def _ensure_brave_trip_table():
    """飞书「Brave熔断日志」表（幂等）：时间/原因/HTTP状态/剩余额度/进程内第几次/备注。"""
    app_token = FEISHU_ATK
    def _list_tables():
        resp = _feishu_api("GET", f"/bitable/v1/apps/{app_token}/tables?page_size=200")
        return ((resp.get("data") or {}).get("items") or []) if isinstance(resp, dict) else []
    tid = None
    try:
        for t in _list_tables():
            if t.get("name") == _BRAVE_TRIP_LOG_TABLE_NAME:
                tid = t.get("table_id"); break
    except Exception:
        tid = None
    if not tid:
        resp = _feishu_api("POST", f"/bitable/v1/apps/{app_token}/tables",
                           {"table": {"name": _BRAVE_TRIP_LOG_TABLE_NAME,
                                      "default_view_name": "全部",
                                      "fields": [{"field_name": "时间", "type": 1},
                                                 {"field_name": "原因", "type": 1},
                                                 {"field_name": "HTTP状态", "type": 1},
                                                 {"field_name": "Brave剩余额度", "type": 1},
                                                 {"field_name": "进程内第几次", "type": 1},
                                                 {"field_name": "备注", "type": 1}]}})
        tid = (((resp or {}).get("data") or {}).get("table_id")) if isinstance(resp, dict) else None
    return tid


def _persist_brave_trip(reason, status, remaining, now_iso):
    tid = _ensure_brave_trip_table()
    if not tid:
        return False
    label = {"billing": "欠费/未授权(401/402)，已终止本轮",
             "rate_limited": "限流(429)，本轮熔断"}.get(reason, reason)
    _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
                {"fields": {"时间": now_iso, "原因": label,
                            "HTTP状态": str(status if status is not None else ""),
                            "Brave剩余额度": str(remaining) if remaining is not None else "(未返回)",
                            "进程内第几次": str(_brave_breaker["trip_count"]),
                            "备注": "搜索已快速结束，未在免费引擎上长时间重试"}})
    return True


# 主动获客结果域名黑名单：B2B贸易目录/聚合站、社媒、电商、新闻、招聘等非企业官网。
# 这些站点既不是可开发的买家，也产生 "Global ... trade data" 这类脏公司名。
# 竞品/同行域名：命中即视为同行而非潜在买家，直接从线索中排除（可审计，见丢弃日志）。
_COMPETITOR_HOST_MARKS = (
    "mindrayanimal.com", "mindray.com", "dremed.com", "dreveterinary.com",
    "vetlandmedical.com", "vetland.com", "lifesupport.in", "eickemeyer.com",
    "kruuse.com", "dispomed.com", "vetamac.com", "infiniumvet.com",
    "gradymedical.com", "rwdstco.com", "rwdlife.com", "midmark.com",
    # 全球动物保健/兽医设备制造商（主体身份即厂家，非采购方；host-only 匹配，
    # 经销商页面"提到"这些品牌不受影响）。与 Coze 分类 prompt 的 competitor 名单保持一致
    "zoetis.com", "zoetis.", "zoetisus.com", "msd-animal-health.com", "msd-animal-health.",
    "merck-animal-health.com", "merck-animal-health.", "elanco.com", "elanco.",
    "ceva.com", "ceva.", "virbac.com", "virbac.", "boehringer-ingelheim.com",
    "boehringer-ingelheim.", "dechra.com", "dechra.", "vetoquinol.com",
    "vetoquinol.", "hipra.com", "hipra.",
)

# 竞品名单里的中国厂商。命中竞品后再用这份名单区分「中国同行」和「境外同行」。
# Mindray 是迈瑞；rwdstco / rwdlife 是深圳瑞沃德。名单里其余域名不是中国厂商。
_CHINA_COMPETITOR_HOSTS = (
    "mindray",
    "rwdstco",
    "rwdlife",
)

# 搜索 query 只挂头部竞品的 -site: 排除（Brave 对 query 长度有限制），
# 其余竞品统一交给上面的后置域名过滤兜底。
_COMPETITOR_SITE_EXCLUDE = (
    "mindrayanimal.com", "kruuse.com", "dremed.com",
    "vetlandmedical.com", "eickemeyer.com",
)
# 拼装一次复用：-site:mindrayanimal.com -site:kruuse.com ...
_COMPETITOR_SITE_SUFFIX = " ".join(f"-site:{d}" for d in _COMPETITOR_SITE_EXCLUDE)

# 二手/翻新精确短语排除（不用裸 -used，避免误伤 "used by veterinarians" 等正常公司页）
_SECONDHAND_SUFFIX = '-"used equipment" -"second hand" -"second-hand" -"pre-owned" -refurbished'

_JUNK_HOST_MARKS = (
    # B2B / 贸易数据 / 黄页目录
    "volza.com", "turkishexporter.net", "exportersindia.com", "tradeindia.com",
    "indiamart.com", "go4worldbusiness.com", "alibaba.com", "made-in-china.com",
    "globalsources.com", "tradekey.com", "importgenius.com", "panjiva.com",
    "zauba.com", "52wmb.com", "seair.co.in", "exportgenius", "ec21.com",
    "kompass.com", "europages.com", "thomasnet.com", "yellowpages", "yelp.com",
    "dnb.com", "tridge.com", "coimex", "ambalaj", "customs.info", "exim.com",
    "bizearch", "companylist", "hotfrog", "cylex", "brownbook", "findyello",
    "businesslist", "listcompany", "companieslist",
    # 电商 / 零售平台
    "amazon.", "ebay.", "etsy.com", "aliexpress.com", "walmart.com",
    # 二手设备交易平台 / 分类信息广告
    "equipnet.com", "3diequipment.com", "intriquip.com", "usedvetequipment.com",
    "machineseeker.", "vetecom.co.uk", "dotmed.com", "labx.com", "kitmondo.com",
    "gumtree.", "quoka.", "craigslist.org", "facebook.com/marketplace",
    # 通用兽医供应商目录/黄页（非单一公司主体）
    "vetsuppliersdirectory", "suppliersdirectory",
    "veterinarydirectory", "vetdirectory",
    # 社媒 / 内容 / 论坛
    "linkedin.com", "facebook.com", "instagram.com", "youtube.com", "youtu.be",
    "twitter.com", "x.com", "tiktok.com", "pinterest.com", "reddit.com",
    "quora.com", "medium.com", "wordpress.com", "blogspot.com", "tumblr.com",
    "wikipedia.org", "wikidata.org", "glassdoor", "indeed.com", "naukri.com",
    "jobstreet", "glassdoor", "trustpilot.com", "crunchbase.com", "bloomberg.com",
    "reuters.com", "prnewswire.com", "businesswire.com", "wsj.com", "ft.com",
    "forbes.com", "marketresearch", "grandviewresearch", "fortunebusinessinsights",
    # 搜索引擎自身
    "duckduckgo.com", "bing.com", "google.com", "google.", "yahoo.com", "mojeek.com",
)

# 非目标站点。匹配看 _is_non_target_host：整域名相等，或主机以「.名单项」结尾。
# 名单写注册域名，不写裸词。裸词「yandex」接不上 yandex.com.tr，也会挡不住 www 前缀。
_NON_TARGET_HOSTS = (
    # 搜索引擎
    "yandex.com", "yandex.com.tr",
    # 电商平台
    "trendyol.com", "hepsiburada.com", "n11.com", "sahibinden.com", "subito.it",
    # 二手平台
    "machinio.com", "bimedis.com",
    # B2B 目录
    "all.biz", "turkish-manufacturers.com", "turkishhealthcare.org", "uretia.com",
    "sanayiplatformu.com", "makinaturkiye.com", "justdial.com", "agriexpo.online",
    # 展会目录
    "medicalexpo.com", "expomedistanbul.com",
    # 图片站
    "gettyimages.com", "istockphoto.com", "123rf.com",
    # 文档分享
    "scribd.com", "slideshare.net", "sharepoint.com",
    # 论文库与出版
    "sciencedirect.com", "europepmc.org", "ovid.com", "researchgate.net", "wiley.com",
    "jove.com", "bjaed.org", "theclinics.com", "utppublishing.com",
    # 招聘
    "jooble.org",
    # 博客平台
    "tistory.com",
    # 协会学会
    "asahq.org", "aana.com", "ecri.org", "casrai.org", "aspcapro.org",
    # 医院
    "apollohospitals.com", "clevelandclinic.org", "ufhealth.org",
    # 市场研究
    "mordorintelligence.com", "datainsightsreports.com",
    # 政府与国际组织
    "europa.eu", "bel.tr",
    # 土耳其政府域名
    "gov.tr",
    # 论坛
    "eksisozluk.com",
    # 行业媒体
    "globalpetindustry.com", "aa.com.tr", "mavimarmaragazetesi.com",
    "vettimes.com", "vettimes.co.uk", "inderes.dk",
    # 工具与其他
    "lego.com", "percdn.com", "kurationai.com", "fullegal.com", "belcert.com",
    "dgroute.com", "icliniq.com", "geekymedics.com", "techtitute.com",
    "neurotransmitter.net", "medikaltopluluk.org", "vetlexicon.com",
    "knowledge.manus.amboss.com",
    # 被黑子域
    "info.dk-vet.com",
    # 牙科设备
    "anzhedentalfactory.com",
)


def _strip_www(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


def _platform_mark_hit(host: str, mark: str) -> bool:
    """平台类黑名单按"域名主体"匹配（IT 要求），一次覆盖所有国别后缀：
    取 mark 的第一个标签作为平台主体（europages.com / europages. 都是 europages；
    alibaba.com 是 alibaba；machineseeker. 是 machineseeker），
    只要 host 中存在"完全相等"的域名标签即命中（host 各标签逐段比较）。
    逐段相等可挡 europages.co.uk/.de/.fr、www.europages.com，同时不误伤
    europages-vet-clinic.com（标签是 europages-vet-clinic，不等于 europages）。
    注意：竞品名单不走这里，仍用精确子串，避免误挡同主域名的企业官网。"""
    h = _strip_www(host)
    key = mark.split(".", 1)[0].strip()
    if not key:  # 形如 ".com" 等异常 mark，忽略
        return False
    return key in h.split(".")


def _is_competitor_host(host: str) -> bool:
    return any(mark in host for mark in _COMPETITOR_HOST_MARKS)


def _is_china_competitor_host(host: str) -> bool:
    return any(mark in host for mark in _CHINA_COMPETITOR_HOSTS)


def _is_junk_result_url(url: str) -> bool:
    try:
        from urllib.parse import urlparse
        host = urlparse(url).netloc.lower()
    except Exception:
        return True
    if not host:
        return True
    # 平台/目录/二手等：按域名主体匹配，覆盖全部国别后缀
    if any(_platform_mark_hit(host, m) for m in _JUNK_HOST_MARKS):
        return True
    # 域名本身即目录/黄页站（如 vetsuppliersdirectory.com.au、xxx-directory.net），非单一公司主体
    if "directory" in host:
        return True
    return False


def _host_forced_page_type(url: str) -> str:
    """规则层域名强制分类（不依赖 Coze）：
    - 命中竞品域名 → competitor（固定 5 分，系统排除）；
    - 命中平台/黄页/二手域名主体（含国别后缀，如 businesslist.co.ke、europages.co.uk）→ directory（10 分）。
    无可判定返回空串。用于 Coze 误判/未跑时的硬兜底，防止竞品与黄页混入公司页高分。"""
    try:
        from urllib.parse import urlparse
        host = urlparse((url or "").lower()).netloc.lower()
    except Exception:
        return ""
    if not host:
        return ""
    if any(mark in host for mark in _COMPETITOR_HOST_MARKS):
        return "competitor"
    if any(_platform_mark_hit(host, m) for m in _JUNK_HOST_MARKS):
        return "directory"
    if "directory" in host:
        return "directory"
    return ""


def _apply_host_page_override(page_type: str, buyer_type: str, url: str) -> tuple:
    """域名强制分类覆盖：命中竞品/平台黄页 host 时，以规则判定为准（压过 Coze 误判）。
    返回 (page_type, buyer_type)。竞品→competitor；平台黄页→directory。"""
    forced = _host_forced_page_type(url)
    if forced:
        return forced, buyer_type
    return page_type, buyer_type


def _is_non_target_host(host: str) -> bool:
    """整域名匹配。host 等于名单项，或 host 以「.名单项」结尾，才算命中。"""
    host = (host or "").lower().split(":")[0].strip(".")
    if not host:
        return False
    return any(host == mark or host.endswith("." + mark) for mark in _NON_TARGET_HOSTS)


def _filter_junk_results(results: list):
    """剔除聚合站/社媒结果，返回 (干净结果, 被过滤数)。"""
    def _keep(url: str) -> bool:
        if _is_junk_result_url(url):
            return False
        try:
            from urllib.parse import urlparse
            host = urlparse(url or "").netloc.lower()
        except Exception:
            host = ""
        return not _is_non_target_host(host)

    clean = [r for r in results if _keep(r.get("url", ""))]
    return clean, len(results) - len(clean)


def _search_locale(market_code=None):
    """所选市场的 gl、hl、google_domain。未指定时读土耳其文件。"""
    from app.judge.markets import load_market, search_params
    return search_params(load_market(market_code))


def _market_phase(market_code, text):
    """进度仍是一条。指定了市场时，阶段里写上这个市场的名字。"""
    if not market_code:
        return text
    try:
        from app.judge.markets import market_label
        label = market_label(market_code)
    except Exception:
        label = ""
    if not label:
        return text
    return f"{label}：{text}"


def _serpapi_search(query: str, num: int = 10, start: int = 0, timeout: int = 20, locale=None) -> list:
    """SerpAPI Google 搜索。返回 [{title, url, snippet}]。异常不吞。"""
    import urllib.parse as _up
    import urllib.request as _ur
    import urllib.error as _ue
    from app.judge.markets import serp_query_params
    key = (os.getenv("SERPAPI_KEY") or "").strip()
    if not key:
        print("[serpapi] SERPAPI_KEY 未配置")
        raise RuntimeError("SERPAPI_KEY 未配置")
    fields = serp_query_params(query, locale or _search_locale(None), num=num, start=start)
    fields["api_key"] = key
    qs = _up.urlencode(fields)
    url = "https://serpapi.com/search?" + qs

    def _once():
        if _search_task_log is not None:
            _search_task_log.serp_http += 1
        req = _ur.Request(url, headers={"Accept": "application/json"}, method="GET")
        try:
            with _ur.urlopen(req, timeout=timeout) as resp:
                return getattr(resp, "status", 200), resp.read().decode("utf-8", "ignore")
        except _ue.HTTPError as e:
            return e.code, ""

    def _call(max_attempts=2):
        last = None
        for attempt in range(max_attempts):
            try:
                return _once()
            except (TimeoutError, _ue.URLError) as exc:
                last = exc
                if max_attempts == 1:
                    print("[serpapi] start=10 超时，跳过第二页")
                    raise RuntimeError("start=10 超时，跳过第二页") from last
                print(f"[serpapi] 读取超时，第 {attempt + 1} 次")
        print("[serpapi] SerpAPI 请求失败：超时")
        raise RuntimeError("SerpAPI 请求失败：超时") from last

    # 第二页超时不重试。第一页仍重试一次。
    _attempts = 1 if start == 10 else 2
    code, body = _call(_attempts)
    if code != 200:
        if code == 401:
            print("[serpapi] SerpAPI Key 无效")
            raise RuntimeError("SerpAPI Key 无效")
        if code == 429:
            print("[serpapi] SerpAPI 配额已用完")
            raise RuntimeError("SerpAPI 配额已用完")
        code, body = _call(_attempts)
        if code == 401:
            print("[serpapi] SerpAPI Key 无效")
            raise RuntimeError("SerpAPI Key 无效")
        if code == 429:
            print("[serpapi] SerpAPI 配额已用完")
            raise RuntimeError("SerpAPI 配额已用完")
        if code != 200:
            print(f"[serpapi] SerpAPI 请求失败：{code}")
            raise RuntimeError(f"SerpAPI 请求失败：{code}")
    data = json.loads(body) if body else {}
    organic = data.get("organic_results")
    if not organic:
        print("[serpapi] SerpAPI 无结果")
        return []
    return [{
        "title": item["title"],
        "url": item["link"],
        "snippet": item.get("snippet", ""),
    } for item in organic]


def _multi_engine_search(query: str, timeout: int = 6, skip_brave: bool = False,
                         deadline: float = None, locale=None) -> list:
    """只调 SerpAPI。返回 [{title, url, snippet}]。

    每个词只搜第 1 页，start=0，num=10。
    词与词之间的 1.1 秒在调用方。这里不再翻第二页。
    timeout、skip_brave、deadline 保留签名，上游还在传。
    skip_brave 和 deadline 不再使用。timeout 是旧引擎的短超时，不往下传。
    """
    # skip_brave、deadline 保留给调用方，SerpAPI 不再使用。
    raw = []
    failed_pages = 0
    try:
        raw.extend(_serpapi_search(query, num=10, start=0, timeout=20, locale=locale))
    except RuntimeError as exc:
        if "超时" not in str(exc):
            raise
        failed_pages += 1
        print("[serpapi] start=0 超时，本词第一页跳过")
    clean, junk_n = _filter_junk_results(raw)
    _lead_search_diag["last_query_stats"] = {
        "raw": len(raw), "junk": junk_n, "clean": len(clean),
    }
    note = f"原始{len(raw)}/过滤聚合{junk_n}/有效{len(clean)}"
    if failed_pages:
        note += f"/超时页{failed_pages}"
    _lead_search_diag["engine_status"]["serpapi"] = note
    if clean:
        _lead_search_diag["last_ok_engine"] = "serpapi"
    return clean


def _search_ddg_leads(query: str, timeout: int = 8, skip_brave: bool = False,
                      deadline: float = None, locale=None) -> list:
    """主动获客搜索（多引擎兜底），返回 [{title, url, snippet}]。"""
    return _multi_engine_search(query, timeout=min(timeout, 6),
                                skip_brave=skip_brave, deadline=deadline, locale=locale)



# 纯产品/通用名词（小写）：标题剥离这些词后若没有任何"品牌实词"，说明不是公司名
_PRODUCT_GENERIC_WORDS = {
    "veterinary", "vet", "animal", "pet", "hospital", "clinic", "equipment",
    "device", "devices", "machine", "machines", "anesthesia", "anaesthesia",
    "ventilator", "ventilators", "monitor", "monitors", "monitoring", "pump",
    "pumps", "surgical", "medical", "medicine", "health", "healthcare",
    "care", "product", "products", "category", "system", "systems", "supply",
    "supplies", "new", "best", "top", "for", "sale", "price", "prices", "buy",
    "shop", "store", "online", "wholesale", "supplier", "suppliers",
    "manufacturer", "manufacturers", "distributor", "dealer", "importer",
    "exporter", "trade", "trading", "the", "and", "of", "in", "with", "co",
    "inc", "ltd", "llc", "gmbh", "corp", "group",
    # 西语/葡语产品通名（南美/西班牙/葡萄牙市场标题常用）
    "maquina", "maquinas", "máquina", "máquinas", "de", "del", "la", "el", "y",
    "anestesia", "veterinaria", "veterinário", "veterinaria", "equipos",
    "equipamento", "equipamentos", "mascotas", "mascote", "animalia",
    "para", "com", "por", "venta", "precio", "compra", "produto", "produtos",
    "producto", "productos", "categoria", "categoría", "tienda",
    # 土耳其语产品/角色通名（已按 ş→s ğ→g ı→i ö→o ü→u ç→c 归一化）
    "anestezi", "cihaz", "cihazlar", "cihazlari", "cihazi", "cihazlarin",
    "medikal", "veteriner", "veterinerlik", "tibbi", "tip",
    "makine", "makinesi", "makineleri", "ekipman", "ekipmani", "ekipmanlari",
    "urun", "urunleri", "urunler", "hizmet", "hizmetleri", "hizmetler",
    "saglik", "distributor", "distributoru", "distributorleri",
    "tedarikci", "tedarikcisi", "ithalatci", "ithalatcisi",
    "toptanci", "toptancisi", "bayi", "bayisi", "satici", "saticisi",
    "uretici", "ureticisi", "imalatci", "imalatcisi",
}


# 多级公共后缀（国家二级域 + 通用后缀），整体从域名尾部剥掉，避免 .co.za 残个 "za"
_MULTI_PUBLIC_SUFFIXES = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "com.au", "net.au", "org.au", "edu.au",
    "co.nz", "co.za", "org.za", "co.ke", "or.ke", "ac.ke", "go.ke",
    "com.br", "com.mx", "com.ar", "co.in", "co.id", "co.th", "co.kr", "co.jp",
    "com.cn", "com.tr", "com.eg", "com.ng", "com.sg", "com.my", "com.ph",
    "com.vn", "com.co", "com.pe", "com.cl", "com.py", "com.uy", "com.ve",
    "co.ve", "com.ec", "com.gt", "com.cr", "com.pa", "com.do", "co.tz",
    "or.tz", "ac.tz", "go.tz", "co.ug", "ac.ug", "co.gh", "com.gh",
    "co.cm", "co.ao", "co.mz", "co.zm", "co.zw", "co.bw", "co.na",
}
# 单标签后缀：通用 gTLD + 国家/地区 ccTLD（两字母一律视为后缀，品牌名里基本不会只有国家码）
_SINGLE_PUBLIC_SUFFIXES = {
    "com", "org", "net", "io", "co", "info", "biz", "gmbh", "ltd", "inc", "llc",
    "shop", "store", "online", "site", "health", "vet", "care", "group", "za",
    "uk", "au", "nz", "ke", "tz", "ug", "gh", "ng", "eg", "cm", "ao", "mz",
    "zm", "zw", "bw", "na", "br", "mx", "ar", "cl", "co", "pe", "py", "uy",
    "ve", "ec", "gt", "cr", "pa", "do", "in", "id", "th", "kr", "jp", "cn",
    "tr", "sg", "my", "ph", "vn", "de", "fr", "es", "it", "pt", "nl", "pl",
    "us", "ca", "eu", "me",
}
# 通用主机/二级标签（非品牌）
_GENERIC_HOST_LABELS = {
    "www", "shop", "store", "online", "get", "buy", "us", "uk", "eu",
    "en", "www2", "m", "mail", "info", "contact", "order", "orders",
}


def _brand_from_domain(url: str) -> str:
    """从企业域名推断品牌名：apexx-equipment.com -> Apexx Equipment。
    先剥多级公共后缀(.co.za/.com.au)，再剥单标签 gTLD/ccTLD 和通用主机标签，
    连字符/点拆词后首字母大写。无法判断返回空串。"""
    try:
        from urllib.parse import urlparse
        host = urlparse(url).netloc.lower().split(":")[0]
        labels = [p for p in host.split(".") if p]
        if len(labels) >= 2:
            tail2 = ".".join(labels[-2:])
            if tail2 in _MULTI_PUBLIC_SUFFIXES:
                labels = labels[:-2]
        if labels and labels[-1] in _SINGLE_PUBLIC_SUFFIXES:
            labels = labels[:-1]
        words = []
        for lab in labels:
            if lab in _GENERIC_HOST_LABELS or lab.isdigit() or len(lab) <= 1:
                continue
            words.extend(w for w in lab.split("-") if w)
        words = [w for w in words if w not in _GENERIC_HOST_LABELS and not w.isdigit() and len(w) > 1]
        if not words:
            return ""
        brand = " ".join(words).replace("_", " ")
        # 全是产品/类目通名词则不算品牌
        toks = re.findall(r"[a-z]+", brand.lower())
        if toks and all(t in _PRODUCT_GENERIC_WORDS for t in toks):
            return ""
        return " ".join(w.capitalize() for w in brand.split())
    except Exception:
        return ""


def _fold_turkish(s: str) -> str:
    """土耳其字母折成 ASCII。İ 必须在 lower 之前替换，lower 之后要清掉组合附加点。"""
    s = s.replace("İ", "i").replace("Ş", "s").replace("Ğ", "g")
    s = s.lower()
    s = s.replace("\u0307", "")
    for src, dst in (("ş", "s"), ("ğ", "g"), ("ı", "i"), ("ö", "o"), ("ü", "u"), ("ç", "c")):
        s = s.replace(src, dst)
    return s


def _is_product_phrase(name: str) -> bool:
    """标题/公司名是否只是纯产品短语（没有任何品牌专名）。"""
    if not name:
        return True
    folded = _fold_turkish(name)
    toks = [t for t in re.findall(r"[a-z0-9]+", folded)]
    if not toks:
        return True
    brand_words = [t for t in toks if t not in _PRODUCT_GENERIC_WORDS]
    return len(brand_words) == 0


# 搜索结果标题里常见的"页面样板"噪音前缀（导航/电商/门户口吻），不是公司名的一部分
_COMPANY_NOISE_PREFIX_RE = re.compile(
    r"^\s*(?:welcome\s+to(?:\s+the)?|the\s+official\s+(?:site|website|homepage)\s+of|"
    r"official\s+(?:site|website|homepage)\s+of|home\s*page|homepage|"
    r"company\s+home(?:\s*page)?|about(?:\s+us)?|shop\s+for|shop\s+online(?:\s+for)?|"
    r"sa(?:'s|’s)?\s+number\s+one|"
    r"africa(?:'s|’s)?\s+number\s+one|number\s+one|"
    r"leading|premier|top\s*rated|best)\s+",
    re.I,
)
# 仅当整串就是单个通用导航/电商词时才剥离（避免第二轮把品牌里的 animal/home 误吃）
_COMPANY_NOISE_BARE_RE = re.compile(
    r"^\s*(?:home|shop|store|buy|order|get|find|visit|find\s+your|visit\s+our)\s+",
    re.I,
)
# 尾部样板噪音（分页/站点口吻），剥离后仍是公司名主体
_COMPANY_NOISE_SUFFIX_RE = re.compile(
    r"\s*(?:[-–|,·•]\s*)?(?:home\s*page|homepage|official\s+website|official\s+site|"
    r"website|web\s*site|home|welcome|about\s+us|contact\s+us)\s*$",
    re.I,
)
# 剥离后若剩下的全是这些"非品牌"词，说明标题没有公司主体 → 回退用域名品牌
_COMPANY_NONBRAND_WORDS = _PRODUCT_GENERIC_WORDS | {
    "home", "page", "homepage", "website", "site", "official", "welcome",
    "about", "us", "contact", "portal", "company", "number", "one", "south",
    "africa", "africas", "agriculture", "agricultural", "agricultureand",
    "livestock", "farming", "farm", "farms", "poultry", "agrovet", "agro",
    "marketplace",
}


def _strip_company_name_noise(name: str, url: str) -> str:
    """剥掉搜索标题里的页面样板噪音（Company home page / Shop for … / SA's number one …），
    还原公司名；只对最终保留的公司型线索使用。剥完若已无品牌主体，则用域名品牌兜底。"""
    c = (name or "").strip()
    if not c:
        return _brand_from_domain(url)
    # 第一轮：多词样板前缀；仅当整串是单个导航词时才剥裸词；最多两轮防止叠加前缀
    for i in range(2):
        new = _COMPANY_NOISE_PREFIX_RE.sub("", c, count=1).strip(" -–|,·•")
        if new == c:
            new = _COMPANY_NOISE_BARE_RE.sub("", c, count=1).strip(" -–|,·•")
        if new == c:
            break
        c = new
    c = _COMPANY_NOISE_SUFFIX_RE.sub("", c).strip(" -–|,·•")
    if not c:
        return _brand_from_domain(url)
    toks = re.findall(r"[a-z0-9]+", c.lower())
    if not toks or all(t in _COMPANY_NONBRAND_WORDS for t in toks):
        return _brand_from_domain(url)
    # 剥离后若整体仍是全小写（品牌大写信息在原标题里已丢失），做首字母规范化
    if c == c.lower():
        c = " ".join(w.capitalize() for w in c.split())
    return c[:80]


# 电商货架/购物路径特征：在线商店的商品详情/分类/购物车页，是同行卖家货架而非买家主体
_SELLER_PATH_MARKS = (
    "/product/", "/products/",  # 单数商品详情页与复数商品列表页（zzolive.com/products/...）
    "/product-category/", "/product-categories/", "/collections/",
    "/shop/", "/store/", "/cart", "/checkout", "/wishlist",
    "/item/", "/goods/", "/categoria/", "/categorias/", "/produto/", "/produtos/",
    # 通用分类/栏目页（equipnet.com/category/... 这类二手/零售平台的商品聚合页）
    "/category/", "/categories/",
    # 厂商/网站的"找经销商/分销商"栏目页（是厂家招商页，不是买家主体）
    "/distributors/", "/dealers/", "/resellers/",
    # 二手设备站点的二手专区路径
    "/used/", "/used-equipment", "/second-hand/", "/secondhand/", "/pre-owned/", "/preowned/",
    # 拍卖/竞拍栏目（vetecom.co.uk/auction-practice、站点 /auctions/ 列表；只按路径段，不放 query 层）
    "/auction", "/auctions",
)

# 子域名中的电商/产品站特征（如 products.covetrus.com, shop.example.com）
_SELLER_SUBDOMAIN_MARKS = (
    "products.", "shop.", "store.", "catalog.", "catalogue.", "ecommerce.", "ecom.",
)


def _is_seller_or_section_url(url: str) -> bool:
    # 去掉查询串后统一补一个结尾斜杠：栏目根 URL（如 /distributors/、/used/）经 rstrip 会丢斜杠
    # 而漏判，故改成"保证有结尾斜杠"，使 /xxx/ 段标记既能匹配栏目根也能匹配其子路径
    u = (url or "").lower().split("?")[0]
    if not u.endswith("/"):
        u += "/"
    # 检查路径
    if any(mark in u for mark in _SELLER_PATH_MARKS):
        return True
    # 检查子域名（如 products.covetrus.com）
    try:
        from urllib.parse import urlparse
        parsed = urlparse(u)
        domain = parsed.netloc.lower()
        if any(domain.startswith(mark) for mark in _SELLER_SUBDOMAIN_MARKS):
            return True
    except Exception:
        pass
    return False


# 政府/教育等非买家主体的公共部门二级域（仅对两位字母国家后缀做组合判断，避免误伤 go.com 这类商业站）
_GOV_EDU_SLD = {"gov", "go", "gob", "gouv", "govt", "mil", "edu", "ac", "org", "bel", "k12"}
# 官方贸易/出口指南路径特征（如 trade.gov/country-commercial-guides/...-distribution-sales-channels）
_TRADE_GUIDE_MARKS = (
    "country-commercial-guides", "country-commercial-guide",
    "distribution-sales-channels", "trade.gov/",
)


def _is_gov_edu_result(url: str) -> bool:
    """政府/军队/教育/官方贸易指南页：不是买家公司主体，命中即丢弃。
    判定只看域名后缀（.gov/.mil/.edu，以及两位国家后缀加 gov/edu/ac/org/bel/k12 等二级域）
    与官方指南路径，不看正文，避免误判提到政府的正常公司。"""
    u = (url or "").lower().split("?")[0]
    try:
        from urllib.parse import urlparse
        host = urlparse(u).netloc.lower().split(":")[0]
        labels = [p for p in host.split(".") if p]
        if len(labels) >= 2:
            tld = labels[-1]
            sld = labels[-2]
            if tld in ("gov", "mil", "edu"):           # .gov / .mil / .edu 直接命中
                return True
            # 两位国家后缀 + gov/go/gob/gouv/govt/mil/edu/ac 二级域
            if len(tld) == 2 and tld.isalpha() and sld in _GOV_EDU_SLD:
                return True
    except Exception:
        pass
    # 官方出口/贸易指南页（trade.gov 的 country-commercial-guides）
    path = u.split("://", 1)[-1]
    if any(m in path for m in _TRADE_GUIDE_MARKS):
        return True
    return False


# B2B 撮合/电商平台标题自述（是平台而非单一买家公司）。只看标题，不看正文（正文常出现 platform 一词）。
_PLATFORM_TITLE_RE = re.compile(
    r"(?:b2b\s+(?:marketplace|platform|portal)|business[\s-]to[\s-]business\s+(?:platform|marketplace)|"
    r"(?:medical|health(?:care)?|veterinary|vet|animal|pharma(?:ceutical)?|online)\s+marketplace\b|"
    r"\bmarketplace\s+for\b|\bnumber\s+one\s+\w+\s+marketplace\b|"
    r"online\s+trading\s+platform|procurement\s+portal|tender\s+portal)",
    re.I,
)


def _is_platform_title(title: str) -> bool:
    """标题自述为 B2B/电商撮合平台或采购门户（非单一买家）→ True。"""
    return bool(title and _PLATFORM_TITLE_RE.search(title))


# 二手/翻新设备：标题或URL命中即判为二手交易页（只看标题与URL，不看摘要，避免 "systems used by vets" 误杀）
_SECONDHAND_TITLE_RE = re.compile(
    r"(?:\bused\b\s+(?:vet(?:erinary)?|medical|animal|an[aes]+the[sz]ia|surgical|pharma\w*|equipment|machine|device|system"
    r"|ventilators?|ventilation|breathing)"
    r"|\bsecond[\s\-]?hand\b|\bpre[\s\-]?owned\b|\brefurbished\b|used\s+vet\s+equipment|"
    r"vehicles\s+and\s+vet\s+boxes"
    # 兽医/医疗设备拍卖（equipment/machine/ventilator/breathing 等与 auction 同标题共现，前后 40 字内）
    r"|\b(?:vet(?:erinary)?|medical|animal|surgical|pharma\w*|equipment|devices?|machines?|ventilators?|ventilation|breathing)\b"
    r"[^\n.]{0,40}\bauctions?\b"
    r"|\bauctions?\b[^\n.]{0,40}\b(?:vet(?:erinary)?|medical|animal|surgical|pharma\w*|equipment|devices?|machines?|ventilators?|ventilation|breathing)\b)",
    re.I,
)


def _is_secondhand_result(url: str, title: str) -> bool:
    t = (title or "").lower()
    if _SECONDHAND_TITLE_RE.search(title or ""):
        return True
    u = (url or "").lower().split("?")[0]
    # URL 中二手语义段：usedvetequipment.com、/used/、/second-hand/、?used-medical 等
    if re.search(r"(^|[/.\-])used([/.\-]|vet|medical|equipment|machine)", u):
        return True
    if re.search(r"second[\-]?hand|pre[\-]?owned|refurbished", u):
        return True
    return False


# 工厂/制造商卖家：标题以工厂身份自述（同行卖家，非采购方）。保守匹配，避免误伤正文提及工厂的买家。
_MANUFACTURER_TITLE_RE = re.compile(
    r"(?:manufacturer\s*[/|·-]?\s*(?:company|factory|supplier)"
    r"|supplies?\s+manufacturer|factory\s*[/|]\s*(?:company|manufacturer)"
    # SEO 着陆页典型形态：以 Manufacturer(s) 结尾，或 Manufacturer 连续/重复堆叠
    r"|manufacturers?\s+manufacturers?"
    r"|manufacturers?\s*$)",
    re.I,
)


def _is_manufacturer_title(title: str) -> bool:
    return bool(_MANUFACTURER_TITLE_RE.search(title or ""))


# 国家/地区域名后缀 → 国家英文名（仅在标题/摘要识别不到国家时兜底补全，不用于硬过滤）
_TLD_COUNTRY_MAP = {
    ".co.za": "South Africa", ".com.au": "Australia", ".co.ke": "Kenya",
    ".com.br": "Brazil", ".com.mx": "Mexico", ".com.ar": "Argentina",
    ".co.uk": "United Kingdom", ".ac.uk": "United Kingdom",
    ".de": "Germany", ".fr": "France", ".es": "Spain", ".it": "Italy",
    ".nl": "Netherlands", ".pl": "Poland", ".pt": "Portugal",
    ".vn": "Vietnam", ".th": "Thailand", ".co.id": "Indonesia",
    ".com.ph": "Philippines", ".com.sg": "Singapore", ".com.my": "Malaysia",
    ".co.nz": "New Zealand", ".ca": "Canada", ".com.tr": "Turkey", ".tr": "Turkey",
    ".mx": "Mexico", ".br": "Brazil", ".ar": "Argentina",
    ".ae": "United Arab Emirates", ".sa": "Saudi Arabia", ".eg": "Egypt",
    ".com.ng": "Nigeria", ".co.in": "India", ".jp": "Japan", ".kr": "South Korea",
    ".cl": "Chile", ".com.co": "Colombia", ".com.pe": "Peru", ".com.ec": "Ecuador",
    ".com.uy": "Uruguay", ".com.py": "Paraguay", ".com.bo": "Bolivia",
    ".cz": "Czech Republic", ".dk": "Denmark", ".no": "Norway",
    ".se": "Sweden", ".fi": "Finland", ".il": "Israel",
    ".eu": "欧洲",
}


def _country_from_tld(url: str) -> str:
    """从域名后缀兜底识别国家；识别不到返回空串。只补全、不过滤。

    同一主机命中多条后缀时取最长的那条，避免 .tr 把 .com.tr 截走。
    """
    from urllib.parse import urlparse
    try:
        raw = (url or "").strip()
        if raw and "://" not in raw and not raw.startswith("//"):
            raw = "https://" + raw
        host = urlparse(raw).netloc.lower().split(":")[0].strip(".")
    except Exception:
        return ""
    if not host:
        return ""
    best = ""
    best_len = -1
    for suffix, country in _TLD_COUNTRY_MAP.items():
        if host.endswith(suffix) and len(suffix) > best_len:
            best = country
            best_len = len(suffix)
    if best:
        return best
    m = re.search(r"\.([a-z]{2})$", host)
    if m:
        two = "." + m.group(1)
        return _TLD_COUNTRY_MAP.get(two, "")
    return ""


# 电话国家码 → 入库用的英文国名。最长前缀优先（+971 不能被当成 +97）。
# 覆盖判型兜底点名的四国，加上英德法意西俄印波埃及南非阿联酋沙特，以及当前 27 国词池。
# 英国写 UK，与库里多数「欧洲 - UK」一致；United Kingdom 只在别名里折过去。
from app.judge.country_fingerprint import (
    CALLING_CODE_COUNTRY as _CALLING_CODE_COUNTRY,
    assess_region,
    collect_fingerprint_hits,
    region_fields_if_allowed,
    turkish_mark_country,
)
_COUNTRY_STORE_ALIAS = {
    "United Kingdom": "UK",
}
# 只做土耳其语。词要够特别，避免英文里常见的 tip / clinic。
_TR_EVIDENCE_MARKS = (
    "veteriner",
    "veterinerlik",
    "anestezi",
    "anestezik",
    "cihazı",
    "cihazi",
    "tıp",
    "tıbbi",
    "medikal",
    "türkiye",
    "turkiye",
)
_REGION_UNKNOWN_TOKENS = frozenset({"", "未知", "其他", "unknown", "n/a", "-"})


def _region_needs_country(value: str) -> bool:
    """地区为空，或整段/国家段是未知、其他。已有具体国家（含「其他 - Turkey」）不改。"""
    text = str(value or "").strip()
    if text.casefold() in _REGION_UNKNOWN_TOKENS:
        return True
    if "-" in text:
        country = re.split(r"\s*-\s*", text, maxsplit=1)[1].strip()
        return country.casefold() in _REGION_UNKNOWN_TOKENS
    return False


def _contact_text(value) -> str:
    """电话等多值字段收成一段文本。列表按分号拼，避免 _tv 用逗号把号码粘在一起。"""
    if isinstance(value, list):
        bits = []
        for item in value:
            if isinstance(item, dict):
                bits.append(str(item.get("text") or item.get("name") or ""))
            else:
                bits.append(str(item))
        return "; ".join(bit.strip() for bit in bits if str(bit).strip())
    return _tv(value)


def _country_from_phone(raw: str) -> str:
    """从电话国家码反推国家。多值按分号拆开，取第一段能对上的。对不上返回空串。"""
    text = str(raw or "")
    if not text.strip():
        return ""
    codes = sorted(_CALLING_CODE_COUNTRY, key=len, reverse=True)
    for part in re.split(r"[;；]", text):
        compact = re.sub(r"[^\d+]", "", part)
        plus = compact.find("+")
        if plus < 0:
            continue
        digits = re.sub(r"\D", "", compact[plus + 1:])
        if not digits:
            continue
        for code in codes:
            if digits.startswith(code):
                return _CALLING_CODE_COUNTRY[code]
    return ""


def _country_from_tr_evidence(text: str) -> str:
    """判型证据里的土耳其语特征词。只认土耳其，认不出返回空串。"""
    return turkish_mark_country(text, _TR_EVIDENCE_MARKS)


def _lead_country_urls(loaded, site: str, current_site: str):
    """补国家时看的地址：这次官网、库里的官网、搜索来源。去重保序。"""
    urls = []
    loaded = loaded or {}
    for raw in (site, current_site, _tv(loaded.get("官网")), _tv(loaded.get("搜索来源"))):
        url = str(raw or "").strip()
        if url and url not in urls:
            urls.append(url)
    return urls


def _first_domain_country(urls) -> str:
    for url in urls or []:
        country = _country_from_tld(url or "")
        if country:
            return country
    return ""


def _infer_lead_country(phone: str, websites, evidence: str):
    """电话国家码、域名后缀、土耳其语证据，按这个顺序。返回 (国家, 命中路)。"""
    country = _country_from_phone(phone)
    if country:
        return country, "phone"
    if isinstance(websites, str):
        websites = [websites]
    for url in websites or []:
        country = _country_from_tld(url or "")
        if country:
            return country, "tld"
    if _country_from_tr_evidence(evidence):
        return "Turkey", "lang"
    return "", ""


def _format_lead_region(country: str) -> str:
    """写成库里的英文国名，不再拼地区前缀。"""
    return _COUNTRY_STORE_ALIAS.get((country or "").strip(), (country or "").strip())


def _fill_unknown_region(record_id: str, fields: dict, site: str, current_site: str, evidence: str):
    """地区还是空或未知时，用三路兜底补国家。读不到原值、或三路都没有信号，就保持原样。"""
    loaded = _load_lead_fields(record_id)
    if not loaded:
        return
    current = _tv(loaded.get("地区")).strip()
    if not _region_needs_country(current):
        return
    urls = _lead_country_urls(loaded, site, current_site)
    country, _path = _infer_lead_country(_contact_text(loaded.get("电话")), urls, evidence or "")
    region = _format_lead_region(country)
    if region:
        fields["地区"] = region



# ===== 假线索识别规则（优化2） =====
_FAKE_LEAD_PATTERNS = [
    # 市场报告类
    re.compile(r"market\s*size", re.I),
    re.compile(r"market\s+growth", re.I),
    re.compile(r"growth\s*\[?\s*20\d{2}", re.I),
    # 新闻稿/发货类
    re.compile(r"delivered\s+to", re.I),
    re.compile(r"shipped\s+to", re.I),
    # 二手设备类
    re.compile(r"used\s+equipment", re.I),
    re.compile(r"second[\s\-]hand", re.I),
    # 预测报告类（未来年份 + Growth/Forecast）
    re.compile(r"(203[0-9]|202[6-9]).{0,15}(growth|forecast|projection)", re.I),
    re.compile(r"(growth|forecast|projection).{0,15}(203[0-9]|202[6-9])", re.I),
    # 目录/列表/合集类
    re.compile(r"^list\s+of", re.I),
    re.compile(r"^top\s+\d+\s+", re.I),
    re.compile(r"^\d+\s+best\s+", re.I),
    re.compile(r"^\d+\s+top\s+", re.I),
    # 通用导航页
    re.compile(r"^our\s+distributors\b", re.I),
    re.compile(r"^our\s+partners\b", re.I),
    re.compile(r"^our\s+clients\b", re.I),
    re.compile(r"^our\s+suppliers\b", re.I),
    # 纯国家名标题（前后无其他有意义内容）
    re.compile(r"^(chile|brazil|india|china|mexico|colombia|peru|ecuador)$", re.I),
    # Wikipedia / 百科类
    re.compile(r"wikipedia", re.I),
    re.compile(r"^home\s*[-|]", re.I),
]

# 标题长度检测关键词（优化3）
_TITLE_PRODUCT_KEYWORDS = re.compile(
    r"\b(anesthe[sz]ia|ventilat|monitor|surgical|equipment|device|instrument|apparatus)\b",
    re.I
)

def _is_fake_lead_title(title: str) -> bool:
    """检查标题是否匹配假线索模式（市场报告/新闻稿/二手设备/预测报告）。
    返回 True 表示是假线索，应丢弃或标低分。"""
    if not title:
        return False
    return any(p.search(title) for p in _FAKE_LEAD_PATTERNS)


def _is_long_title_product_page(title: str) -> bool:
    """标题长度 > 50 字符且包含产品关键词 → 大概率是新闻稿/产品页，标低分。"""
    if not title or len(title) <= 50:
        return False
    return bool(_TITLE_PRODUCT_KEYWORDS.search(title))


# 标题按分隔符切开后，整段等于这些词就视为导航，跳到下一段。比对前先折土耳其字母。
_TITLE_NAV_SEGMENTS = {
    "ara", "anasayfa", "iletisim", "hakkimizda", "urunler", "hizmetler",
    "kurumsal", "hakkinda", "menu", "home", "search",
}


def _split_title_segments(title: str) -> list:
    """按 |、" - "、逗号、破折号、冒号切开。连字符只切两侧有空格的，避免把 Vet-Zon 切成 Vet。"""
    parts = [title or ""]
    for sep in ("|", " - ", ",", "–", ":", "："):
        nxt = []
        for part in parts:
            nxt.extend(part.split(sep))
        parts = nxt
    return [p.strip() for p in parts if p.strip()]


def _pick_company_segment(title: str) -> str:
    """前三段里，跳过导航词和纯产品短语，返回第一个公司名段。都不行返回空。"""
    for seg in _split_title_segments(title)[:3]:
        if _fold_turkish(seg) in _TITLE_NAV_SEGMENTS:
            continue
        if _is_product_phrase(seg):
            continue
        return seg
    return ""


_DOMAIN_NAME_PREFIXES = ("www2.", "www.", "shop.", "store.", "en.", "tr.", "mt.", "m.")
_DOMAIN_NAME_SUFFIXES = (
    ".com.tr", ".org.tr", ".net.tr", ".gov.tr", ".edu.tr", ".bel.tr", ".biz.tr",
    ".com", ".net", ".org", ".vet", ".eu", ".co", ".io", ".info", ".biz", ".tr",
)


def _company_from_domain(url: str) -> str:
    """从网址的注册域名推公司名。推不出来返回空字符串。"""
    if not (url or "").strip():
        return ""
    try:
        from urllib.parse import urlparse
        raw = url.strip()
        if "://" not in raw:
            raw = "https://" + raw
        host = urlparse(raw).netloc.lower().split(":")[0].strip(".")
        if not host:
            return ""
        changed = True
        while changed and host:
            changed = False
            for prefix in _DOMAIN_NAME_PREFIXES:
                if host.startswith(prefix):
                    host = host[len(prefix):]
                    changed = True
                    break
        for suffix in _DOMAIN_NAME_SUFFIXES:
            if host.endswith(suffix) and len(host) > len(suffix):
                host = host[: -len(suffix)]
                break
        host = host.strip(".")
        if not host:
            return ""
        # books.akademisyen.net 去掉 .net 后还剩子域，公司名取最右边一段
        label = host.rsplit(".", 1)[-1]
        name = " ".join(part.capitalize() for part in label.replace("-", " ").split())
        if not name or len(name) < 4:
            return ""
        tokens = re.findall(r"[a-z0-9]+", name.lower())
        if tokens and all(token in _PRODUCT_GENERIC_WORDS for token in tokens):
            return ""
        return name
    except Exception:
        return ""


def _extract_company_info(title: str, snippet: str, url: str) -> dict:
    """从搜索结果中提取公司信息。公司名优先用域名，推不出来再用标题。"""
    text = f"{title} {snippet}".lower()
    name_fail = ""
    name_source = "title"
    from_domain = _company_from_domain(url) if url else ""
    if from_domain:
        company = from_domain
        name_source = "domain"
    else:
        # 提取公司名（跳过开头的导航段）
        company = _pick_company_segment(title)
        # 去掉通用词
        for word in ["veterinary", "animal", "hospital", "equipment", "supplier",
                      "importer", "distributor", "wholesale", "official",
                      "manufacturer", "distributors", "suppliers", "manufacturers",
                      "company", "companies", "corporation", "services", "solutions",
                      "products", "international", "global", "worldwide"]:
            company = company.replace(word, " ").replace("  ", " ").strip()
        company = re.sub(r'\s+', ' ', company).strip()

        # 剥离后若只是纯产品短语（无品牌）或空串，尝试用域名品牌
        if _is_product_phrase(company) or len(company) < 2:
            domain_brand = _brand_from_domain(url)
            if domain_brand:
                company = domain_brand
            else:
                if _is_product_phrase(company):
                    name_fail = "去掉通用词后只剩产品短语，域名也抽不出品牌"
                elif not company:
                    name_fail = "去掉通用词后公司名为空，域名也抽不出品牌"
                else:
                    name_fail = f"去掉通用词后只剩「{company}」，短于 2 个字符，域名也抽不出品牌"
                company = ""

        # 如果公司名只有一个词且是常见通用词（如国家名），也尝试用域名
        if company and company.lower() in _COUNTRY_NAMES_ONLY:
            domain_brand = _brand_from_domain(url)
            if domain_brand:
                company = domain_brand
            else:
                name_fail = "公司名只是国家或地区名，域名也抽不出品牌"
                company = ""

        # 如果公司名以 "List of" / "Our " / "About " 等开头，尝试用域名
        low_company = company.lower()
        bad_company_starts = ("list of", "our ", "about ", "the ", "welcome",
                              "home", "contact", "find ", "top ", "best ",
                              "manufacturer of", "distributor of")
        if any(low_company.startswith(p) for p in bad_company_starts):
            domain_brand = _brand_from_domain(url)
            if domain_brand:
                company = domain_brand
            else:
                name_fail = "公司名以目录或导航词开头，域名也抽不出品牌"
                company = ""

        # 剥离标题里的页面样板噪音（Company home page / Shop for … / SA's number one …），
        # 剥完无品牌主体则用域名品牌兜底；只影响最终保留的公司名
        if company:
            _stripped = _strip_company_name_noise(company, url)
            if _stripped:
                company = _stripped

    # 识别国家
    country = ""
    region = ""
    for c, r in _SEARCH_COUNTRIES.items():
        if c.lower() in text:
            country = c
            region = r
            break

    # 识别产品需求
    demands = []
    product_keywords = {
        "anesthesia machine": "麻醉机", "ventilator": "呼吸机",
        "injection pump": "注射泵", "patient monitor": "监护仪",
        "surgical equipment": "手术设备", "hospital equipment": "医院设备",
    }
    for kw, cn in product_keywords.items():
        if kw in text:
            demands.append(cn)

    # 判断是否明确采购意向
    is_importer = any(w in text for w in ["import", "distributor", "dealer",
                      "wholesale", "supplier", "procurement", "purchase", "buy"])
    is_hospital = any(w in text for w in ["hospital", "clinic", "veterinary clinic",
                    "animal care", "vet center"])

    return {
        "company_name": company[:80],
        "country": country,
        "region": region,
        "product_demand": "、".join(demands) if demands else "兽用医疗设备",
        "is_importer": is_importer,
        "is_hospital": is_hospital,
        "name_fail": name_fail,
        "name_source": name_source,
    }


# 非公司主体页面的标题特征（展会联系页、活动页、目录页等）
_NON_COMPANY_TITLE_PREFIXES = (
    "contact ", "contact our", "about ", "find a", "find your", "join ",
    "register ", "sign up", "login", "log in", "exhibitor list",
    "exhibitor directory", "sponsor ", "become a", "apply ", "submission",
    "schedule", "agenda", "program", "welcome to", "home -", "homepage",
    # 列表/目录/合集页
    "list of", "list: ", "directory of", "catalog of", "catalogue of",
    "top ", "best ", "leading ", "major ", "key ",
    # 通用导航/站点页
    "home", "our distributors", "our partners", "our clients",
    "our suppliers", "our team", "our services", "our products",
    "meet the", "meet our",
)
# 非公司主体页面的标题关键词（出现在标题任意位置即过滤）
_NON_COMPANY_TITLE_KEYWORDS = (
    "exhibitor information", "exhibitor service", "exhibitor resources",
    "exhibitor success", "exhibitor warning", "exhibitor rules",
    "partner pr opportunities", "expo hall", "events archives",
    "industry partners supporting", "support veterinary education",
    "continuing education", "skillshop", "overview vmx",
    "new trends in veterinary", "trust your veterinary",
    "north american veterinary community",
    # 展会官网泛页面（不是参展商公司）
    "exhibitors", "exhibitor list", "exhibitor directory",
    "press release", "career advice", "newsroom",
    # 列表/目录/合集类
    "list of", "directory of", "directory", "top 10", "top 20", "top 50", "top 100",
    "best companies", "leading companies", "major companies",
    # 新闻/博客/文章类
    "news", "blog", "article", "journal", "magazine",
    "guide", "clinical", "purchase", "resource", "comprehensive",
    "importance", "benefit", "advantage", "overview", "introduction",
    "explained", "understanding", "how to", "what is",
    "指南", "教程", "详解", "介绍", "概述", "原理", "优势", "好处", "如何", "什么",
    "press release", "announces", "announced",
    # 招聘/维基/百科类
    "wikipedia", "wiki", "linkedin company",
    "hiring", "careers", "jobs", "job openings",
    # 社交/视频平台
    "facebook", "instagram", "youtube", "twitter", "tiktok",
    # 市场报告/行业分析
    "market report", "market analysis", "industry report", "industry analysis",
    "market size", "market share", "market forecast",
    # 土耳其语产品页特征（已按 ş→s ğ→g ı→i ö→o ü→u ç→c 归一化）
    # icin 单独成词匹配，不能用子串，否则会命中 içinde → icinde
    "marka", "model", "icin", "fiyat", "fiyati", "fiyatlari",
    "ikinci el", "sifir", "kampanya", "indirim",
)


def _is_non_company_title(title: str) -> bool:
    """判断标题是否不是公司主体页面（展会联系页、活动页、目录页等）。"""
    low = (title or "").lower().strip()
    if any(low.startswith(p) for p in _NON_COMPANY_TITLE_PREFIXES):
        return True
    folded = _fold_turkish(title or "")
    for kw in _NON_COMPANY_TITLE_KEYWORDS:
        if kw == "icin":
            if re.search(r"(?<![a-z0-9])icin(?![a-z0-9])", folded):
                return True
            continue
        if kw in folded:
            return True
    return False


def _rate_lead_quality(info: dict) -> str:
    """质量评级：A=明确进口/采购+目标市场匹配，B=动物医院+目标市场，C=其他"""
    if info.get("is_importer") and info.get("country"):
        return "A"
    if info.get("is_hospital") and info.get("country"):
        return "B"
    if info.get("country"):
        return "B"
    return "C"


def _lead_val(lead_info: dict, *keys) -> str:
    """从线索字典里按多个候选 key（英文/中文）取第一个非空值。"""
    for k in keys:
        v = lead_info.get(k)
        if v is None:
            continue
        s = str(v).strip()
        if s:
            return s
    return ""


def _real_website(url: str) -> bool:
    """判定官网是否为真实企业站点（过滤搜索引擎/聚合页假网址）。"""
    if not url:
        return False
    u = url.strip().lower()
    if not (u.startswith("http://") or u.startswith("https://") or u.startswith("www.")):
        return False
    return not any(m in u for m in _BAD_SITE_MARKS)


def _real_email(val: str) -> bool:
    """判定是否存在真实可用的邮箱地址（含@与域名，且不是示例/占位）。"""
    if not val:
        return False
    m = _EMAIL_RE.search(val)
    if not m:
        return False
    addr = m.group(0).lower()
    local, _, domain = addr.partition("@")
    if not local or domain in ("example.com", "domain.com", "email.com", "xxx.com"):
        return False
    if domain.endswith((".png", ".jpg", ".jpeg", ".gif")):
        return False
    return True


def _pick_real_website(lead_info: dict) -> str:
    """从候选字段中挑出第一个真实企业官网；来源网址/搜索引擎页一律排除。
    补搜成功后内存 lead 的英文 website 装的是真官网，初始搜索时它装的是来源网址，
    故统一用 _real_website 校验过滤。"""
    for k in ("official_website", "官网", "website"):
        u = _lead_val(lead_info, k)
        if _real_website(u):
            return u
    return ""


def _lead_is_reachable(lead_info: dict) -> bool:
    """可达性硬门槛：有真实邮箱 / 官网 / 决策人 / LinkedIn 任一即视为可触达。
    注意：只认真实企业官网；信号「搜索来源」是来源网页（新闻/B2B目录/搜索引擎），
    不能当作企业官网，否则无联系方式的线索会被误判为可触达。"""
    if _real_email(_lead_val(lead_info, "email_pattern", "邮箱格式", "联系邮箱", "email")):
        return True
    if _pick_real_website(lead_info):
        return True
    if _lead_val(lead_info, "decision_maker", "决策人"):
        return True
    if _lead_val(lead_info, "linkedin", "LinkedIn"):
        return True
    return False


def _grade_from_score(score) -> str:
    """评级唯一出口：严格跟分数走。>=80=A，>=60=B，其余=C。
    修复历史问题：Coze 重评分只回写分数、评级仍停在落库初评，导致 8 分却给 A 级话术。"""
    try:
        s = int(float(score))
    except (TypeError, ValueError):
        return "C"
    if s >= 80:
        return "A"
    if s >= 60:
        return "B"
    return "C"


# 非公司页（目录/平台/新闻/导航/竞品等被排除主体）的固定分：与 Coze 提示词口径一致
_EXCLUDED_PAGE_SCORES = {
    "competitor": 5,
    "directory": 10,
    "b2b_platform": 10,
    "news_report": 10,
    "navigation": 10,
}


def _is_excluded_page_type(page_type: str) -> bool:
    return (page_type or "").strip().lower() in _EXCLUDED_PAGE_SCORES


def _excluded_page_score(page_type: str) -> int:
    """非公司页固定分：竞品 5，其余非公司页 10；未知页型返回 -1 表示"不适用"。"""
    return _EXCLUDED_PAGE_SCORES.get((page_type or "").strip().lower(), -1)


def _finalize_lead_score(score, lead_info: dict, page_type: str, buyer_type: str) -> int:
    """分数唯一收口：非公司页固定分（竞品5/其余10）；company+manufacturer 同行压5；
    其余真实公司走可达性闸门。保证被排除主体不占用公海高分排序位置。"""
    pt = (page_type or "").strip().lower()
    bt = (buyer_type or "").strip().lower()
    if _is_excluded_page_type(pt):
        return _excluded_page_score(pt)
    if pt == "company" and bt == "manufacturer":
        return 5
    return _apply_score_gate(score, lead_info, pt, bt)


def _rule_finalized_classification(page_type: str, buyer_type: str, lead: dict) -> bool:
    """三档分流的第一档（IT 2026-09-20）：规则层是否已能"完全定性"。
    命中 → 跳过 Coze、落库即固定分+系统排除、不触发补搜。一档只包含两类高置信主体：
      1) host/规则明确的非公司页（竞品 competitor / 黄页 directory / 平台 / 新闻 / 导航）；
      2) 假标题、长标题产品页（_score_penalty，规则已给固定低分）。
    注意（IT 2026-09-20 补充）：规则粗判 company+manufacturer **不进一档**——标题/粗判
    容易误伤 "Authorized Manufacturer Distributor" 这类经销商，统一降二档送 Coze 复核。
    host 强制的 manufacturer 若未来出现，可凭 host 标记单独判，当前 host 只强制 competitor/directory。
    字段全空（unknown）→ 第三档送 Coze 定夺。判定保守，宁送 Coze 也不漏掉真买家。"""
    pt = (page_type or "").strip().lower()
    if _is_excluded_page_type(pt):          # directory/b2b_platform/news_report/navigation/competitor
        return True
    if lead.get("_score_penalty"):          # 假标题/长标题产品页，规则已给固定低分
        return True
    return False


def _rule_finalized_category(page_type: str, buyer_type: str, lead: dict) -> str:
    """一档跳过 Coze 的线索，返回写入「系统排除」的**具体类别**（IT 2026-09-20）：
    competitor / directory / b2b_platform / news_report / navigation /
    invalid_title（假标题）/ product_shelf（长标题货架/产品页）。非一档返回空串。"""
    pt = (page_type or "").strip().lower()
    if _is_excluded_page_type(pt):
        return pt                           # competitor/directory/b2b_platform/news_report/navigation
    if lead.get("_long_title_reason") == "long_title_product_page":
        return "product_shelf"
    if lead.get("_score_penalty"):
        return "invalid_title"
    return ""


# 采购/经销侧买家类型：身份已识别、只差联系方式的真实潜客
_RESELLER_BUYER_TYPES = {"importer", "distributor", "wholesaler", "dealer"}


def _has_direct_contact(lead_info: dict) -> bool:
    """强联系信号：真实邮箱 / 决策人 / LinkedIn 任一存在即可直接触达（不含官网）。
    官网只能证明主体真实，不能直接联系人，故单独拆出，用于闸门分档。"""
    if _real_email(_lead_val(lead_info, "email_pattern", "邮箱格式", "联系邮箱", "email")):
        return True
    if _lead_val(lead_info, "decision_maker", "决策人"):
        return True
    if _lead_val(lead_info, "linkedin", "LinkedIn"):
        return True
    return False


def _apply_score_gate(score, lead_info: dict, page_type: str = "", buyer_type: str = "") -> int:
    """评分出口闸门，按可触达强度分三档（IT 2026-09-20 定稿）：
    1) 有强联系信号（真实邮箱/决策人/LinkedIn）→ 不封顶，按真实分；
    2) 无强联系，但有真实官网 + page_type=company + buyer_type∈
       importer/distributor/wholesaler/dealer → 封顶 59（C 里排名最高，补全后自然升 B）；
    3) 其余（四要素皆空且非合格公司）→ 仍封顶 45。
    59 而非 60：保留"B(≥60)=至少能联系上"的业务语义。"""
    try:
        s = int(float(score))
    except (TypeError, ValueError):
        s = 30
    s = max(0, min(100, s))
    pt = (page_type or "").strip().lower()
    bt = (buyer_type or "").strip().lower()
    if _has_direct_contact(lead_info):
        return s
    if pt == "company" and bt in _RESELLER_BUYER_TYPES and _pick_real_website(lead_info):
        return min(s, 59)
    return min(s, 45)


def _rule_fallback_score(lead_info: dict, page_type: str = "", buyer_type: str = "") -> int:
    """规则兜底打分：Coze工作流不可用时使用。A=90/B=60/C=30 + 补搜信息加分；
    出口同样经过可达性三档闸门（强联系不封顶/真经销商官网封顶59/其余封顶45）。"""
    grade = _lead_val(lead_info, "confidence", "评级") or "C"
    base_score = {"A": 90, "B": 60, "C": 30}.get(grade, 30)
    bonus = 0
    if _real_website(_lead_val(lead_info, "website", "官网", "搜索来源")):
        bonus += 5
    if _lead_val(lead_info, "industry", "行业"):
        bonus += 3
    if _real_email(_lead_val(lead_info, "email_pattern", "邮箱格式", "联系邮箱", "email")):
        bonus += 5
    return _apply_score_gate(min(100, base_score + bonus), lead_info, page_type, buyer_type)


def _get_sales_coze_pat() -> str:
    """销售系统（线索打分/开发信）专用PAT：优先读独立变量 COZE_SALES_PAT，
    避免与背景图功能共用的 COZE_PAT 互相影响。未配置则返回空串由调用方回退。"""
    return (os.getenv("COZE_SALES_PAT", "")
            or getattr(settings, "COZE_SALES_PAT", "")
            or getattr(settings, "coze_sales_pat", "") or "")


def _coze_workflow_run(workflow_id: str, parameters: dict, timeout: int = 60) -> dict:
    """同步调用 Coze workflow/run，返回解析后的输出 dict。失败抛异常。
    输出约定：工作流结束节点返回的字段会被组装进 data（JSON字符串）。"""
    import urllib.request as _ur
    pat = (_get_sales_coze_pat()
           or getattr(settings, "COZE_PAT", "") or getattr(settings, "coze_pat", "") or "")
    if not pat or not workflow_id:
        raise RuntimeError("COZE_PAT 或 workflow_id 未配置")
    payload = {"workflow_id": workflow_id, "parameters": parameters}
    req = _ur.Request(
        "https://api.coze.cn/v1/workflow/run",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {pat}",
            "Content-Type": "application/json; charset=utf-8",
        },
        method="POST",
    )
    with _ur.urlopen(req, timeout=timeout) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    if result.get("code") != 0:
        raise RuntimeError(f"Coze workflow code={result.get('code')} msg={result.get('msg','')}")
    data = result.get("data", {})
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            raise RuntimeError(f"Coze data 非JSON: {data[:200]}")
    return data if isinstance(data, dict) else {}


def _extract_scoring_payload(data: dict) -> dict:
    """从工作流返回中提取 total_score/breakdown/recommendation。
    兼容两种接线：(a)结束节点各字段已是独立值 (b)每个字段都装了整份JSON字符串。"""
    def _maybe_load(v):
        if isinstance(v, str):
            s = v.strip()
            if s.startswith("{"):
                try:
                    return json.loads(s)
                except Exception:
                    return None
        return None

    total = data.get("total_score")
    # 情况b：total_score 是一整份 JSON 字符串
    embedded = _maybe_load(total)
    if embedded and ("total_score" in embedded):
        return {
            "total_score": embedded.get("total_score"),
            "breakdown": embedded.get("breakdown", ""),
            "recommendation": embedded.get("recommendation", ""),
            "page_type": embedded.get("page_type", ""),
            "buyer_type": embedded.get("buyer_type", ""),
        }
    # 情况a：字段已各归各位
    return {
        "total_score": total,
        "breakdown": data.get("breakdown", ""),
        "recommendation": data.get("recommendation", ""),
        "page_type": data.get("page_type", ""),
        "buyer_type": data.get("buyer_type", ""),
    }


# 页面类型 / 买家类型枚举（与 Coze Lead_Score 提示词保持一致）
_PAGE_TYPES = ("company", "directory", "b2b_platform", "news_report", "navigation", "competitor")
_BUYER_TYPES = ("importer", "distributor", "wholesaler", "dealer",
                "hospital", "clinic", "manufacturer")

# 页面类型规则粗判：URL 路径 + 标题（Coze 返回前先写初值，返回后由 AI 覆盖）
_RULE_PAGE_TYPE_HINTS = (
    ("directory", ("/directory", "/directories", "/categories", "/category",
                   "/list-of", "list-of-", "/sellers", "/companies")),
    ("b2b_platform", ("alibaba.com", "made-in-china", "tradeindia", "indiamart",
                      "globalsources", "europages", "kompass", "thomasnet")),
    ("news_report", ("/news", "/press", "/article", "/blog", "prnewswire",
                     "businesswire", "reuters", "/media")),
    ("navigation", ("/sitemap", "/tag/", "/tags/", "/search?", "/index/")),
)
_RULE_PAGE_TITLE_HINTS = (
    ("directory", ("list of", "top 10", "top 20", "best companies", "directory",
                   "companies in", "suppliers in", "our distributors", "where to buy")),
    ("news_report", ("news", "report", "press release", "announces", "market research")),
)
# 买家类型规则粗判（仅在判定为公司页时有意义）
_RULE_BUYER_HINTS = (
    ("importer", ("importer", "import", "importacion", "importadora")),
    ("distributor", ("distributor", "distribuidor", "distribution", "distribute")),
    ("wholesaler", ("wholesale", "wholesaler", "mayorista")),
    ("dealer", ("dealer", "dealership", "reseller", "agent")),
    ("hospital", ("animal hospital", "veterinary hospital", "pet hospital", "hospital veterin")),
    ("clinic", ("clinic", "clinica", "veterinary center", "vet center")),
    ("manufacturer", ("manufacturer", "manufacturing", "factory", "producer", "fabricante")),
)


def _rule_guess_page_type(url: str = "", title: str = "", snippet: str = "") -> str:
    """规则法粗判页面类型，返回枚举值；无法判断时返回 unknown。Coze 结果返回后覆盖。"""
    u = (url or "").lower()
    t = f"{title or ''} {snippet or ''}".lower()
    for ptype, marks in _RULE_PAGE_TYPE_HINTS:
        if any(m in u for m in marks):
            return ptype
    for ptype, marks in _RULE_PAGE_TITLE_HINTS:
        if any(m in t for m in marks):
            return ptype
    return "company" if (url or title) else "unknown"


def _rule_guess_buyer_type(url: str = "", title: str = "", snippet: str = "") -> str:
    """规则法粗判买家类型，返回枚举值；无法判断时返回 unknown。Coze 结果返回后覆盖。"""
    blob = f"{title or ''} {snippet or ''} {url or ''}".lower()
    for btype, marks in _RULE_BUYER_HINTS:
        if any(m in blob for m in marks):
            return btype
    return "unknown"


def _normalize_page_type(v: str) -> str:
    v = (v or "").strip().lower()
    return v if v in _PAGE_TYPES else ""


def _normalize_buyer_type(v: str) -> str:
    v = (v or "").strip().lower()
    return v if v in _BUYER_TYPES or v == "unknown" else ""


async def call_coze_scoring_workflow(lead_info: dict) -> tuple:
    """已停用。搜索、补搜、启动迁移、定时任务都不再调用。
    函数保留。排除改由本地规则 _local_exclude_reason 写入「系统排除」。
    调用Coze Lead_Score工作流AI打分，返回 (score:int, page_type:str, buyer_type:str)。
    - 入参兼容英文/中文字段名；
    - 打分前清洗脏公司名（搜索词短语），且脏名不向 product 白嫖关键词；
    - 同时把 source_url/page_title/page_snippet 传给工作流做页面真实性闸门分类；
    - 出口经过可达性闸门：无邮箱/官网/决策人/LinkedIn 的线索封顶45；
    工作流不可用/解析失败/超时 → 分数规则兜底、分类规则粗判，保证主流程不中断。"""
    wf_id = (getattr(settings, "COZE_LEAD_SCORE_WORKFLOW_ID", None)
             or getattr(settings, "coze_lead_score_workflow_id", "") or "")
    pat = (_get_sales_coze_pat()
           or getattr(settings, "COZE_PAT", "") or getattr(settings, "coze_pat", "") or "")

    raw_company = _lead_val(lead_info, "company_name", "公司/机构", "公司名")
    clean_company = _clean_company_name(raw_company)
    country = _lead_val(lead_info, "country", "国家", "地区")
    raw_product = _lead_val(lead_info, "product", "需求产品", "推荐产品")
    industry = _lead_val(lead_info, "industry", "行业")
    # 只认真实企业官网（补搜得到的站点）；来源网址(website在初始搜索时/搜索来源)不是官网，不参与打分
    website = _pick_real_website(lead_info)
    email_pattern = _lead_val(lead_info, "email_pattern", "邮箱格式", "联系邮箱", "email")
    grade = _lead_val(lead_info, "confidence", "评级") or "C"

    # 页面真实性闸门三要素：搜索命中的原始 URL / 标题 / 摘要
    source_url = (_lead_val(lead_info, "source_url", "搜索来源", "url")
                  or lead_info.get("website", "") or "")
    page_title = _lead_val(lead_info, "page_title", "线索标题", "title")
    page_snippet = _lead_val(lead_info, "page_snippet", "摘要", "snippet")

    # 脏公司名：若产品词直接来自该垃圾短语，不可让它白嫖"产品契合度"
    product = raw_product
    if not clean_company and raw_company:
        if not product or product.lower() in raw_company.lower():
            product = ""

    norm = {
        "company_name": clean_company, "country": country, "product": product,
        "industry": industry, "website": website, "email_pattern": email_pattern,
        "confidence": grade,
        "decision_maker": _lead_val(lead_info, "decision_maker", "决策人"),
        "linkedin": _lead_val(lead_info, "linkedin", "LinkedIn"),
    }

    # 任意兜底路径：分数用规则，分类用 URL+标题+摘要规则粗判（AI 不可用时仍有初值）
    def _fallback():
        pt = _rule_guess_page_type(source_url, page_title, page_snippet)
        bt = _rule_guess_buyer_type(source_url, page_title, page_snippet)
        # 域名强制分类兜底：竞品/平台黄页 host 压过规则粗判（不依赖 Coze）
        pt, bt = _apply_host_page_override(pt, bt, source_url)
        # 非公司页/同行：规则兜底也直接给固定分，不挂 45 占位分，避免与真实未补全公司混排
        if _is_excluded_page_type(pt) or (pt == "company" and bt == "manufacturer"):
            return _finalize_lead_score(0, norm, pt, bt), pt, bt
        return _rule_fallback_score(norm, pt, bt), pt, bt

    if not pat or not wf_id:
        return _fallback()
    parameters = {
        "company_name": clean_company,
        "country": country,
        "product": product,
        "industry": industry,
        "website": website,
        "email_pattern": email_pattern,
        "grade": grade,
        "source_url": source_url,
        "page_title": page_title,
        "page_snippet": page_snippet,
    }
    try:
        data = await asyncio.wait_for(
            asyncio.to_thread(_coze_workflow_run, wf_id, parameters, 60),
            timeout=70)
        parsed = _extract_scoring_payload(data)
        score = parsed.get("total_score")
        score = int(float(score))
        if 0 <= score <= 100:
            # 分类以 AI 为准；AI 没给或给了非法值时回退规则粗判
            page_type = (_normalize_page_type(parsed.get("page_type", ""))
                         or _rule_guess_page_type(source_url, page_title, page_snippet))
            buyer_type = (_normalize_buyer_type(parsed.get("buyer_type", ""))
                          or _rule_guess_buyer_type(source_url, page_title, page_snippet))
            # 域名强制分类兜底：命中竞品/平台黄页 host 时压过 Coze 误判（如 MSD 被判 company）
            page_type, buyer_type = _apply_host_page_override(page_type, buyer_type, source_url)
            # 非公司页固定分（竞品5/其余10）；company+manufacturer 同行5；其余走可达性闸门
            final_score = _finalize_lead_score(score, norm, page_type, buyer_type)
            return final_score, page_type, buyer_type
        return _fallback()
    except asyncio.TimeoutError:
        print(f"[score] Coze打分超时，规则兜底: {clean_company or raw_company}")
        return _fallback()
    except Exception as e:
        print(f"[score] Coze打分失败({e})，规则兜底: {clean_company or raw_company}")
        return _fallback()


# ============================================================
# 异步补搜引擎（轻补搜 → 重评分 → Top5深度补搜）
# 基础搜索立即返回 → 后台线程跑补搜 → 前端轮询看到渐进更新
# ============================================================
_ENRICH_CONCURRENCY = 3      # 最大并发补搜数，避免IP被封
_ENRICH_DELAY = 0.5          # 每条补搜间隔（秒）
_ENRICH_TIMEOUT = 10         # 单条补搜超时（秒）


def _update_leads_record(record_id: str, fields: dict) -> bool:
    """更新飞书线索表单条记录的指定字段。写成功返回 True。"""
    if not record_id:
        return False
    tid = _ensure_leads_table()
    try:
        _feishu_api(
            "PUT",
            f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
            {"fields": fields})
        _invalidate_leads_cache()
        return True
    except Exception as e:
        print(f"[enrich] 更新线索记录失败 ({record_id}): {e}")
        return False


def backfill_lead_grades(apply: bool = False) -> dict:
    """一次性：把全部历史线索的「评级」按 _grade_from_score(综合评分) 重刷，
    修复存量"45分 A级 / 10分 A级"撕裂数据。
    apply=False 仅干跑返回差异清单不写库；apply=True 才逐条 PUT。
    只更新「评级」字段，不动评分/系统排除等其他列。"""
    leads = _fetch_leads(force_refresh=True)
    changes, skipped, errors = [], 0, 0
    for ld in leads:
        rid = ld.get("record_id") or ld.get("_record_id") or ""
        if not rid:
            continue
        raw_score = ld.get("综合评分")
        try:
            score = int(float(raw_score))
        except (TypeError, ValueError):
            score = None
        cur = (ld.get("评级") or "").strip().upper()
        if score is None:
            skipped += 1
            continue
        want = _grade_from_score(score)
        if cur == want:
            skipped += 1
            continue
        # _fetch_leads 返回归一化短键（见 LEADS_FIELD_MAP）：公司机构/认领人/认领状态
        _claimer = (ld.get("认领人") or "").strip()
        _claim_st = (ld.get("认领状态") or "").strip()
        changes.append({"record_id": rid,
                        "company": (ld.get("公司机构") or ld.get("标题") or "")[:40],
                        "score": score, "old_grade": cur or "(空)", "new_grade": want,
                        "claimed": bool(_claimer) or "已认领" in _claim_st,
                        "claimer": _claimer,
                        "url": (ld.get("搜索来源") or "")[:80]})
        if apply:
            try:
                _update_leads_record(rid, {"评级": want})
            except Exception as e:
                errors += 1
                print(f"[backfill] 评级回填失败 {rid}: {e}")
    return {"total": len(leads), "to_change": len(changes),
            "unchanged": skipped, "errors": errors,
            "applied": bool(apply), "changes": changes}


def _search_ddg_single(query: str, timeout: int = 6) -> list:
    """单条DuckDuckGo搜索，返回 [{title, url, snippet}]（复用现有模式）"""
    import urllib.parse as _up
    import urllib.request as _ur
    import urllib.error as _ue
    q = _up.urlencode({"q": query})
    url = "https://html.duckduckgo.com/html/?" + q
    req = _ur.Request(url, headers={
        "User-Agent": _FIND_UA,
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    })
    results = []
    try:
        with _ur.urlopen(req, timeout=timeout) as r:
            html_text = r.read(1_000_000).decode("utf-8", "ignore")
        for m in re.finditer(
                r'<a[^>]+class="result__a"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
                html_text, re.I):
            href = _ddg_real_url(m.group(1))
            title = re.sub(r'<[^>]+>', '', m.group(2)).strip()
            if not href or not title:
                continue
            snippet = ""
            snip_match = re.search(
                re.escape(href[:30]) + r'.*?<a[^>]+class="result__snippet"[^>]*>(.*?)</a>',
                html_text, re.I | re.S)
            if snip_match:
                snippet = re.sub(r'<[^>]+>', '', snip_match.group(1)).strip()[:300]
            results.append({"title": title, "url": href, "snippet": snippet})
            if len(results) >= 5:
                break
    except Exception:
        pass
    return results


# ===== 官网联系页直取（补全升级4） =====
# 只在公司"自家官网"同域抓首页+常见联系/关于页，不跨域、不爬深；只读公开 HTML，不提交表单/不登录。
_CONTACT_PATH_CANDIDATES = (
    "/contact", "/contact-us", "/contactus", "/contacts", "/contact.html",
    "/en/contact", "/en/contact-us", "/about/contact", "/get-in-touch", "/reach-us",
    "/about", "/about-us", "/aboutus", "/about/company", "/company/contact",
    "/imprint", "/impressum", "/kontakt", "/contatti", "/contacto", "/contactez-nous",
)
# Cloudflare cf-email 反混淆
_CF_EMAIL_RE = re.compile(r'<a[^>]+class="__cf_email__"[^>]*data-cfemail="([0-9a-fA-F]+)"', re.I)
# 常见 [at] [dot] 反混淆（info [at] example [dot] com）
_AT_DOT_RE = re.compile(
    r'([A-Za-z0-9._%+\-]{2,})\s*(?:\(|\[|\{)?\s*(?:@|\bat\b|\[at\]|\(at\)|\{at\}|\s+at\s+)\s*(?:\)|\]|\})?\s*'
    r'([A-Za-z0-9.\-]+)\s*(?:\(|\[|\{)?\s*(?:\.|\bdot\b|\[dot\]|\(dot\)|\{dot\}|\s+dot\s+)\s*(?:\)|\]|\})?\s*'
    r'([A-Za-z]{2,})',
    re.I,
)
# 域名停放页典型特征：114–300字节极短正文 + 含 parked / for sale / buy this domain
_PARKING_PAGE_RE = re.compile(r'parked|for sale|buy this domain|domain.*park|this domain.*expired', re.I)
# 已知强反爬/JS 挑战域名：生产机房 IP 的轻量请求过不了（sgcaptcha / Cloudflare / 403），
# 自动补全拿不到联系方式，直接标记转人工。后续实测发现新的同类站点追加到这里。
_KNOWN_ANTIBOT_DOMAINS = {
    # 域名: (反爬说明, 已知联系邮箱[人工核实后登记，供前端弹窗指引；未知留空])
    "valevetequipment.co.uk": ("sgcaptcha JS 挑战", "sales@valevetequipment.co.uk"),
    "burtonsveterinary.com": ("机房 IP 直接 403", ""),
}
# 事务/平台类邮箱，不是销售联系人，抓到也丢弃
_CONTACT_EMAIL_BLOCK = (
    "sentry.io", "wixpress.com", "wordpress.com", "example.com",
    "domain.com", "email.com", "yourdomain", "godaddy", "squarespace",
    "cloudflare", "schema.org", "w3.org", "u0026",
)
_CONTACT_PHONE_RE = re.compile(
    r"(?:tel:|call(?:\s+us)?[:\s]|phone[:\s]|\+?\d[\d\s().\-]{7,}\d)"
)
# 裸电话必须带分隔结构（+国家码 / (区号) / 空格或连字符分段），避免把 JS 时间戳(1789...180)、版本号误判为电话。
# 首段允许 1 位，否则 +961 1 49 77 40 这种区号后紧跟 1 位的号码会被漏掉。
# 段与段之间只吃空格、制表符和连字符，不跨行，避免把下一行号码粘进来。
# 无标签的本土号一律不收，只留 + 开头或 tel:/通话标签邻近的号码。
_PHONE_BARE_RE = re.compile(
    r"(?:\+\d{1,3}[\s.\-]?)?(?:\(\d{1,5}\)[\s.\-]?)?\d{1,5}(?:[ \t\-]\d{2,5}){2,4}"
)
_TEL_HREF_RE = re.compile(r'tel:\s*([+"\d][\d\s().\-]{6,}\d)', re.I)
# 号码左侧通话标签。tel 覆盖 TEL / Tel / TEL:，gsm / phone 不区分大小写。
_PHONE_CALL_LABEL_RE = re.compile(
    r"(?<![A-Za-z])(?:tel(?:ephone)?|gsm|phone|gọi)(?![A-Za-z])|电话",
    re.I,
)
_PHONE_FAX_LABEL_RE = re.compile(
    r"(?<![A-Za-z])(?:faks|fax)(?![A-Za-z])|传真",
    re.I,
)
# 日期形状不是电话。连字符日期会被裸号码正则命中，点号日期会从 tel: 整段收下。
_DATE_SHAPED_RE = re.compile(
    r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}-\d{1,2}-\d{4}|\d{1,2}\.\d{1,2}\.\d{4}"
)
_CONTACT_JOIN = "; "
_CONTACT_LIMIT = 5
_FUNC_EMAIL_LOCALS = (
    "sales", "info", "contact", "enquiries", "inquiry", "inquiries",
    "office", "admin", "export", "orders", "hello", "mail",
)


def _is_date_shaped_phone(text: str) -> bool:
    """候选里出现日期形状则丢弃。去掉空格和开头的 +，tel: 收下的点号日期也算。"""
    compact = re.sub(r"\s+", "", (text or "").strip()).lstrip("+")
    return bool(compact and _DATE_SHAPED_RE.search(compact))


def _split_contact_values(text: str) -> list:
    return [part.strip() for part in str(text or "").split(";") if part.strip()]


def _rank_emails(values) -> list:
    """职能邮箱按名单顺序在前，其余按字母序在后；按小写去重。"""
    found = []
    seen = set()
    for value in values:
        for part in _split_contact_values(value):
            email = part.lower()
            if email in seen:
                continue
            seen.add(email)
            found.append(email)

    def sort_key(email):
        local = email.split("@", 1)[0]
        if local in _FUNC_EMAIL_LOCALS:
            return (0, _FUNC_EMAIL_LOCALS.index(local), email)
        return (1, 0, email)

    found.sort(key=sort_key)
    return found


def _pack_emails(value) -> str:
    ranked = _rank_emails(value if isinstance(value, (list, tuple)) else [value])
    return _CONTACT_JOIN.join(ranked[:_CONTACT_LIMIT])


def _phone_digits(phone: str) -> str:
    return "".join(ch for ch in (phone or "") if ch.isdigit())


def _phone_left_text(text: str, start: int, limit: int = 30) -> str:
    """号码左侧约 30 个可见字符。先多看一段再去掉标签，避免 HTML 把 TEL 挤出窗口。
    只看左侧：右侧往往是下一条的 FAKS，不能拿来否决当前这个 TEL。"""
    chunk = text[max(0, start - 160):start]
    chunk = re.sub(r"<[^>]+>", " ", chunk)
    chunk = re.sub(r"\s+", " ", chunk)
    return chunk[-limit:]


def _phone_left_kind(window: str) -> str:
    """左侧最近的标签。fax 优先于更远的通话标签，通话标签优先于更远的传真。"""
    best = None
    for kind, cre in (("fax", _PHONE_FAX_LABEL_RE), ("call", _PHONE_CALL_LABEL_RE)):
        for match in cre.finditer(window or ""):
            if best is None or match.start() >= best[0]:
                best = (match.start(), kind)
    return best[1] if best else ""


def _inspect_phone_candidates(html: str) -> list:
    """按页面位置列出电话候选。decision 为 keep 或 skip。
    tel: 最高；左侧通话标签次之；+ 区号再次。不是 + 开头、也没有 tel:/通话标签的本土号一律拒。"""
    text = html or ""
    items = []
    for match in _TEL_HREF_RE.finditer(text):
        phone = match.group(1).strip().strip('"').strip()
        digits = _phone_digits(phone)
        if not phone or _is_date_shaped_phone(phone):
            items.append({"phone": phone, "decision": "skip", "reason": "date", "tier": None})
            continue
        if not (7 <= len(digits) <= 15):
            items.append({"phone": phone, "decision": "skip", "reason": "digit_count", "tier": None})
            continue
        items.append({"phone": phone, "decision": "keep", "reason": "tel", "tier": 0})
    for match in _PHONE_BARE_RE.finditer(text):
        phone = match.group(0).strip()
        digits = _phone_digits(phone)
        if not phone or _is_date_shaped_phone(phone):
            items.append({"phone": phone, "decision": "skip", "reason": "date", "tier": None})
            continue
        kind = _phone_left_kind(_phone_left_text(text, match.start()))
        if kind == "fax":
            items.append({"phone": phone, "decision": "skip", "reason": "fax", "tier": None})
            continue
        if not (7 <= len(digits) <= 15):
            items.append({"phone": phone, "decision": "skip", "reason": "digit_count", "tier": None})
            continue
        if kind == "call":
            items.append({"phone": phone, "decision": "keep", "reason": "call_label", "tier": 1})
        elif phone.startswith("+"):
            items.append({"phone": phone, "decision": "keep", "reason": "plus", "tier": 2})
        else:
            items.append({"phone": phone, "decision": "skip", "reason": "unlabeled_local", "tier": None})
    return items


def _collect_phone_candidates(html: str) -> list:
    return [
        (item["tier"], item["phone"])
        for item in _inspect_phone_candidates(html)
        if item["decision"] == "keep"
    ]


def _rank_phones(values) -> list:
    """第一键是置信度档位：tel: > 通话标签 > +区号。第二键位数降序。最多 5 条。
    元组沿用收集时的档位。已经拼好的字符串不再重算档位：上次把非 + 号一律当成同一档，
    位数就变成了实际主键，短的标签号会排到长碎片后面。"""
    ranked = []
    order = 0
    for value in values:
        if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], int):
            parts = [(value[0], str(value[1]).strip(), True)]
        else:
            parts = [(None, part.strip(), False) for part in _split_contact_values(value)]
        for tier, phone, scored in parts:
            order += 1
            if not phone or _is_date_shaped_phone(phone):
                continue
            digits = _phone_digits(phone)
            if not (7 <= len(digits) <= 15):
                continue
            if scored:
                ranked.append((tier, -len(digits), order, phone, digits))
            else:
                ranked.append((0, 0, order, phone, digits))
    ranked.sort(key=lambda item: (item[0], item[1], item[2]))
    out = []
    seen_text = set()
    seen_digits = set()
    for _tier, _neg, _order, phone, digits in ranked:
        if phone in seen_text or digits in seen_digits:
            continue
        seen_text.add(phone)
        seen_digits.add(digits)
        out.append(phone)
        if len(out) >= _CONTACT_LIMIT:
            break
    return out


def _pack_phones(value) -> str:
    ranked = _rank_phones(value if isinstance(value, (list, tuple)) else [value])
    return _CONTACT_JOIN.join(ranked)
# 反爬 / JS 挑战页特征：这类页不含真实联系方式，直接跳过不解析
_ANTIBOT_CHALLENGE_RE = re.compile(
    r"sgcaptcha|cf-challenge|cloudflare|checking your browser|enable javascript and (?:re)?check|captcha",
    re.I,
)
_CONTACT_LINKEDIN_RE = re.compile(r'https?://(?:[\w-]+\.)?linkedin\.com/(?:company|in)/[A-Za-z0-9_.%-]+', re.I)
_CONTACT_PERSON_RE = re.compile(
    r"([A-Z][a-z]+(?:\s+[A-Z]\.)?\s+[A-Z][a-z]+)"
    r"\s*[/,|·\-]?\s*"
    r"(?:MD|Managing Director|CEO|Founder|Owner|Director|President|General Manager|Procurement|Purchasing Manager)",
)
_CONTACT_PERSON_RE2 = re.compile(
    r"(?:MD|Managing Director|CEO|Founder|Owner|Director|President|General Manager)"
    r"\s*[/,|·\-]?\s*([A-Z][a-z]+(?:\s+[A-Z]\.)?\s+[A-Z][a-z]+)",
)


def _site_root(url: str) -> str:
    """归一化出官网根（scheme://host），失败返回空。"""
    try:
        from urllib.parse import urlparse
        p = urlparse(url if "://" in url else "https://" + url)
        if p.scheme not in ("http", "https") or not p.netloc:
            return ""
        return f"{p.scheme}://{p.netloc.lower()}"
    except Exception:
        return ""


def _decode_cf_email(h: str) -> str:
    """解码 Cloudflare cf-email data-cfemail 16 进制串。"""
    try:
        b = bytes.fromhex(h)
        r = b[0]
        return "".join(chr(x ^ r) for x in b[1:])
    except Exception:
        return ""


def _parse_contact_html(html: str, host: str) -> dict:
    """从单页 HTML 提取 邮箱/电话/LinkedIn/联系人；只在同域语境调用。
    增强：Cloudflare cf-email 解码 + [at]/[dot] 混淆还原 + 域名停放页识别。"""
    out = {"email": "", "phone": "", "linkedin": "", "decision_maker": "", "parking": False}
    if not html:
        return out
    # 反爬/JS 挑战页不含真实联系方式（且常带时间戳参数会被误认成电话），直接返回空
    if len(html) < 1200 and _ANTIBOT_CHALLENGE_RE.search(html):
        return out
    # 域名停放页（114–300 字节占位）：不是真企业站，标记后不在本域继续抓
    if 80 < len(html) < 500 and _PARKING_PAGE_RE.search(html[:2000]):
        out["parking"] = True
        return out
    # 1) 邮箱：标准正则 + cf-email 解码 + [at][dot] 混淆；职能邮箱优先
    import html as _html_mod
    txt = _html_mod.unescape(html or "")
    raw_emails = set(_EMAIL_RE.findall(txt))
    for mm in _CF_EMAIL_RE.finditer(html or ""):
        d = _decode_cf_email(mm.group(1))
        if "@" in d:
            raw_emails.add(d)
    for mm in _AT_DOT_RE.finditer(txt):
        cand = f"{mm.group(1)}@{mm.group(2)}.{mm.group(3)}"
        raw_emails.add(cand)
    func = []
    other = []
    seen_em = set()
    for e in raw_emails:
        el = e.lower().strip().strip(".,;:)'\"")
        if el in seen_em:
            continue
        seen_em.add(el)
        if el.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")):
            continue
        if any(b in el for b in _CONTACT_EMAIL_BLOCK):
            continue
        if not _is_valid_email(el):
            continue
        local = el.split("@", 1)[0]
        if local in _FUNC_EMAIL_LOCALS:
            func.append(el)
        else:
            other.append(el)
    out["email"] = _pack_emails(func + other)
    # 2) 电话：tel: 最高，左侧通话标签次之，传真跳过，无标签本土号丢掉。
    candidates = _collect_phone_candidates(txt)
    out["phone_candidates"] = candidates
    out["phone"] = _pack_phones(candidates)
    # 3) LinkedIn 公司主页
    m = _CONTACT_LINKEDIN_RE.search(html)
    if m:
        out["linkedin"] = m.group(0).rstrip('"').rstrip("'")
    # 4) 联系人：头衔+人名
    for pat in (_CONTACT_PERSON_RE, _CONTACT_PERSON_RE2):
        m = pat.search(html)
        if m:
            name = m.group(1).strip()
            # 过滤明显非人名（含常见页脚词）
            if not re.search(r"\b(Cookie|Privacy|Terms|All Rights|Copyright|Contact Us|Find Out)\b", name, re.I):
                out["decision_maker"] = name
                break
    return out


# 判型和自动补全抓页面共用。上限 6，拿不到就等。手动补全不进这里。
_PAGE_FETCH_LIMIT = 6
_page_fetch_slots = threading.Semaphore(_PAGE_FETCH_LIMIT)


class _page_fetch_slot:
    """发一次页面请求前占用一个名额，请求结束就放开，重试等待不占名额。"""

    def __enter__(self):
        _page_fetch_slots.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        _page_fetch_slots.release()
        return False


def _fetch_official_site_contacts(website: str, company: str = "", *, contact_only: bool = False) -> dict:
    """登录官网联系页直取：返回 {email, phone, linkedin, decision_maker, antibot}。
    仅抓公司自家官网（过 _real_website 且非聚合/平台/社媒/政府），最多首页+联系/关于约 4 页，
    单页 8 秒、整步约 30 秒上限；任何失败静默返回已拿到的部分，绝不抛错。
    antibot=True 表示官网存在强反爬/JS 挑战（已知域名或实抓到挑战页），自动补全拿不到，转人工。
    contact_only=True 时只抓联系页，不抓首页和关于页。手动补全保持默认 False。"""
    result = {"email": "", "phone": "", "linkedin": "", "decision_maker": "",
              "antibot": False, "known_email": ""}
    root = _site_root(website or "")
    if not root:
        return result
    # 已知强反爬域名：机房 IP 的轻量请求拿不到真实页面，直接标记转人工，不浪费请求
    _host = ""
    try:
        from urllib.parse import urlparse as _up
        _host = _up(root).netloc.lower()
        for _d, (_note, _known_email) in _KNOWN_ANTIBOT_DOMAINS.items():
            if _host == _d or _host.endswith("." + _d):
                result["antibot"] = True
                result["known_email"] = _known_email or ""
                return result
    except Exception:
        pass
    # 安全闸门：必须是真实企业站，且不是目录/平台/政府/社媒等非公司主体
    if not _real_website(root + "/"):
        return result
    if _is_competitor_host(_host) or _is_junk_result_url(root + "/") or _is_gov_edu_result(root + "/"):
        return result
    try:
        from urllib.parse import urlparse
        host = urlparse(root).netloc.lower()
    except Exception:
        return result
    # 候选页：首页 + 常见联系/关于路径；首页里若出现 contact/about 链接再补（去重、同域）
    # contact_only 不抓首页、不抓关于页，只留联系页。
    _about_only = {"/about", "/about-us", "/aboutus", "/about/company"}
    candidates = [] if contact_only else [root + "/"]
    for path in _CONTACT_PATH_CANDIDATES:
        if contact_only and path in _about_only:
            continue
        candidates.append(root + path)
    seen_pages = set()
    found_emails = []
    found_phones = []
    import time as _time
    from app.judge.fetch_guard import FetchRefusal
    deadline = _time.time() + 30
    for url in candidates:
        if _time.time() > deadline or len(seen_pages) >= 5:
            break
        if url in seen_pages:
            continue
        seen_pages.add(url)
        try:
            with _page_fetch_slot():
                html = _http_get(url, timeout=8)
        except FetchRefusal as refusal:
            if refusal.kind == "antibot":
                result["antibot"] = True
            result["email"] = _pack_emails(found_emails)
            result["phone"] = _pack_phones(found_phones)
            return result
        except Exception:
            continue
        if not html:
            continue
        # 实抓到反爬/JS 挑战页：标记，自动补全对此站不可用，转人工
        if len(html) < 1200 and _ANTIBOT_CHALLENGE_RE.search(html):
            result["antibot"] = True
            continue
        info = _parse_contact_html(html, host)
        # 域名停放页：不是真企业站，标记后不在本域继续抓
        if info.get("parking"):
            result["antibot"] = True
            continue
        if info["email"]:
            found_emails.append(info["email"])
            if not result.get("email_page"):
                result["email_page"] = url
        if info.get("phone_candidates"):
            found_phones.extend(info["phone_candidates"])
        if info["linkedin"] and not result["linkedin"]:
            result["linkedin"] = info["linkedin"]
        if info["decision_maker"] and not result["decision_maker"]:
            result["decision_maker"] = info["decision_maker"]
        # 从首页导航里再发现同域联系/关于链接（最多补 6 个，含多语言）
        # contact_only 不再收集关于页链接。
        if len(seen_pages) <= 1:
            link_re = (
                r"/(contact[\w\-/]*|imprint|impressum|kontakt|contatti|contacto|contactez-nous|get-in-touch|reach-us)(?:/)?$"
                if contact_only else
                r"/(contact[\w\-/]*|about[\w\-/]*|imprint|impressum|kontakt|contatti|contacto|contactez-nous|get-in-touch|reach-us)(?:/)?$"
            )
            for m in re.finditer(r'href=["\']([^"\']+)["\']', html, re.I):
                href = m.group(1).strip().lower()
                if re.search(link_re, href) and len(seen_pages) < 9:
                    if href.startswith("/"):
                        full = root + href
                    elif href.startswith(root):
                        full = href
                    else:
                        continue
                    if full not in seen_pages:
                        candidates.append(full)
    result["email"] = _pack_emails(found_emails)
    result["phone"] = _pack_phones(found_phones)
    return result


async def light_enrich_lead(company_name: str, country: str, website_hint: str = "") -> dict:
    """轻补搜：官网、行业、邮箱格式、电话、决策人、LinkedIn
    优先直取已确认官网的联系页（登录官网抓 /contact /about），搜索引擎摘要仅作兜底。
    单条总耗时控制在可接受范围，抓取失败静默退回搜索逻辑。"""
    result = {"website": "", "industry": "", "email_pattern": "",
              "phone": "", "decision_maker": "", "linkedin": "",
              "antibot": False, "known_email": ""}
    try:
        # ---- 第一步：若已确认真实官网，直接登录联系页取联系方式（成功率远高于摘要正则） ----
        official_site = ""
        hint_root = _site_root(website_hint or "")
        hint_host = ""
        try:
            from urllib.parse import urlparse
            hint_host = urlparse(hint_root or "").netloc.lower()
        except Exception:
            hint_host = ""
        if hint_root and _real_website(hint_root + "/") \
                and not _is_competitor_host(hint_host) \
                and not _is_junk_result_url(hint_root + "/") and not _is_gov_edu_result(hint_root + "/"):
            official_site = hint_root
            result["website"] = website_hint
            site_contacts = await asyncio.get_event_loop().run_in_executor(
                None, _fetch_official_site_contacts, website_hint, company_name)
            if site_contacts.get("email"):
                result["email_pattern"] = site_contacts["email"]
            if site_contacts.get("phone"):
                result["phone"] = site_contacts["phone"]
            if site_contacts.get("decision_maker"):
                result["decision_maker"] = site_contacts["decision_maker"]
            if site_contacts.get("linkedin"):
                result["linkedin"] = site_contacts["linkedin"]
            if site_contacts.get("antibot"):
                result["antibot"] = True
                result["known_email"] = site_contacts.get("known_email", "") or result["known_email"]

        # ---- 第二步：搜索引擎找官网 + 摘要兜底（官网未直取到联系方式时补充） ----
        queries = [
            f'"{company_name}" {country} official website',
            f'"{company_name}" {country} contact email',
        ]
        all_text = ""
        for q in queries:
            sr = await asyncio.get_event_loop().run_in_executor(
                None, _search_ddg_single, q, _ENRICH_TIMEOUT)
            for item in sr:
                u = item.get("url", "")
                # 提取官网：排除搜索引擎/社交媒体/通用目录站
                if u and company_name.lower().split()[0] in u.lower():
                    if not any(skip in u for skip in [
                            "duckduckgo.com", "wikipedia.org", "facebook.com",
                            "linkedin.com", "twitter.com", "youtube.com"]):
                        if not result["website"]:
                            result["website"] = u
                            # 搜索刚发现的官网也尝试登录直取（仅一次，避免拖慢）
                            if not official_site:
                                found_root = _site_root(u)
                                found_host = ""
                                try:
                                    from urllib.parse import urlparse
                                    found_host = urlparse(found_root or "").netloc.lower()
                                except Exception:
                                    found_host = ""
                                if found_root and not _is_competitor_host(found_host) \
                                        and not _is_junk_result_url(found_root + "/"):
                                    sc = await asyncio.get_event_loop().run_in_executor(
                                        None, _fetch_official_site_contacts, u, company_name)
                                    result["email_pattern"] = result["email_pattern"] or sc.get("email", "")
                                    result["phone"] = result["phone"] or sc.get("phone", "")
                                    result["decision_maker"] = result["decision_maker"] or sc.get("decision_maker", "")
                                    result["linkedin"] = result["linkedin"] or sc.get("linkedin", "")
                                    if sc.get("antibot"):
                                        result["antibot"] = True
                                        result["known_email"] = sc.get("known_email", "") or result["known_email"]
                        break
                all_text += " " + item.get("title", "") + " " + item.get("snippet", "")
            await asyncio.sleep(_ENRICH_DELAY)

        # 提取行业关键词
        industry_keywords = {
            "veterinary": "兽医/动物医疗", "animal hospital": "动物医院",
            "clinic": "诊所", "pharmaceutical": "制药", "medical device": "医疗器械",
            "distributor": "经销商", "importer": "进口商", "wholesale": "批发",
            "agriculture": "农业", "livestock": "畜牧业", "pet": "宠物",
        }
        text_lower = all_text.lower()
        found_industries = [cn for kw, cn in industry_keywords.items() if kw in text_lower]
        if found_industries:
            result["industry"] = "/".join(found_industries[:3])

        # 提取邮箱格式（官网直取已有时不再用摘要覆盖）
        if not result["email_pattern"]:
            email_match = re.search(
                r'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', all_text)
            if email_match:
                email = email_match.group(0)
                # 转换为通用格式（如 info@company.com）
                domain = email.split("@")[-1]
                prefix = email.split("@")[0]
                if prefix in ["info", "contact", "sales", "office", "admin"]:
                    result["email_pattern"] = f"{prefix}@{domain}"
                else:
                    result["email_pattern"] = f"info@{domain}"

    except Exception as e:
        print(f"[enrich] 轻补搜失败 ({company_name}): {e}")
    return result


async def deep_enrich_lead(company_name: str, country: str, website: str = "") -> dict:
    """深度补搜：决策人、LinkedIn、进口记录、电话
    组合多维度搜索，提取关键商务信息；有官网时先登录联系页直取。"""
    result = {"decision_maker": "", "linkedin": "", "import_record": "", "phone": "",
              "antibot": False, "known_email": "", "website": website}
    # 官网直取优先：电话/联系人/LinkedIn 从 contact/about 页拿，搜索摘要再补充
    if website:
        try:
            site = await asyncio.get_event_loop().run_in_executor(
                None, _fetch_official_site_contacts, website, company_name)
            result["decision_maker"] = site.get("decision_maker", "")
            result["linkedin"] = site.get("linkedin", "")
            result["phone"] = site.get("phone", "")
            result["antibot"] = bool(site.get("antibot"))
            result["known_email"] = site.get("known_email", "") or ""
            # 官网直取到的真实职能邮箱（区别于 known_email 人工登记）
            result["email"] = site.get("email", "") or ""
        except Exception:
            pass
    loop = asyncio.get_event_loop()
    # 总时限25秒：避免机房IP被免费搜索引擎限流时，多次重试把请求拖到几分钟无响应
    deadline = loop.time() + 25
    try:
        queries = [
            f'"{company_name}" {country} CEO director manager contact',
            f'"{company_name}" LinkedIn',
            f'"{company_name}" {country} import veterinary medical equipment',
        ]
        all_text = ""
        for q in queries:
            if loop.time() >= deadline:
                break
            remaining = max(2.0, deadline - loop.time())
            try:
                # 走多引擎（有Brave key用Brave，否则DDG/Bing兜底），单查询最多8秒
                sr = await asyncio.wait_for(
                    loop.run_in_executor(None, _search_ddg_leads, q, 8),
                    timeout=remaining,
                )
            except asyncio.TimeoutError:
                break
            for item in sr:
                all_text += " " + item.get("title", "") + " " + item.get("snippet", "")
                # 提取LinkedIn链接
                u = item.get("url", "")
                if "linkedin.com" in u and company_name.lower().split()[0] in u.lower():
                    result["linkedin"] = u
            await asyncio.sleep(min(_ENRICH_DELAY, max(0.0, deadline - loop.time())))

        # 提取决策人姓名（从标题/摘要中找常见模式）
        dm_patterns = [
            r'(?:CEO|Director|Manager|Founder|Owner|President|VP)\s*:?\s*([A-Z][a-z]+\s+[A-Z][a-z]+)',
            r'([A-Z][a-z]+\s+[A-Z][a-z]+)\s*(?:CEO|Director|Manager|Founder)',
        ]
        for pat in dm_patterns:
            m = re.search(pat, all_text)
            if m:
                result["decision_maker"] = m.group(1).strip()
                break

        # 提取进口记录线索
        import_keywords = ["import", "distributor", "dealer", "purchase", "procurement"]
        if any(kw in all_text.lower() for kw in import_keywords):
            # 提取包含进口信息的片段
            for sentence in re.split(r'[.!?]', all_text):
                if any(kw in sentence.lower() for kw in import_keywords):
                    clean = re.sub(r'<[^>]+>', '', sentence).strip()[:200]
                    if len(clean) > 20:
                        result["import_record"] = clean
                        break

    except Exception as e:
        print(f"[enrich] 深度补搜失败 ({company_name}): {e}")
    return result


def _recommend_product(demand: str) -> str:
    """根据需求推荐RHC产品型号"""
    if "麻醉机" in demand:
        return _RHC_PRODUCTS[0]
    if "呼吸机" in demand:
        return _RHC_PRODUCTS[1]
    if "注射泵" in demand:
        return _RHC_PRODUCTS[2]
    if "监护仪" in demand:
        return _RHC_PRODUCTS[3]
    if "手术" in demand:
        return _RHC_PRODUCTS[4]
    return _RHC_PRODUCTS[5]


def _generate_ai_suggestion(lead: dict) -> str:
    """生成一句话跟进建议"""
    company = lead.get("company_name", "对方")
    country = lead.get("country", "")
    demand = lead.get("product_demand", "")
    grade = lead.get("confidence", "C")
    if grade == "A":
        return f"{country}{company}有明确采购意向，建议优先WhatsApp/邮件联系，发送{demand}产品目录及报价"
    elif grade == "B":
        return f"建议通过官网邮箱发送产品介绍资料，重点展示{demand}在{country}市场的应用案例"
    else:
        return f"可先通过LinkedIn或展会了解{company}业务详情，再定向推荐{demand}产品"


# 两位国家后缀前面常见的公共二级域。com.tr / co.uk 整段算进注册域名。
_CC_SECOND_LEVELS = {
    "com", "org", "net", "co", "ac", "gov", "edu", "gob", "go", "gouv",
    "govt", "mil", "bel", "k12", "biz", "info", "nom", "or", "ne",
}


def _registrable_domain(url: str) -> str:
    """去掉 www 和子域，只留注册域名。末段是两位国家后缀时，主域带上它：
    en.vegagroup.com.tr → vegagroup.com.tr，books.akademisyen.net → akademisyen.net。"""
    from urllib.parse import urlparse
    raw = (url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        host = urlparse(raw).netloc.lower().split(":")[0].strip(".")
    except Exception:
        return ""
    if host.startswith("www."):
        host = host[4:]
    labels = [part for part in host.split(".") if part]
    if len(labels) < 2:
        return ""
    if len(labels[-1]) == 2 and len(labels) >= 3 and labels[-2] in _CC_SECOND_LEVELS:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _url_path_len(url: str) -> int:
    """路径长度，不含查询参数。空路径和单独的 / 都算 0。没有网址时返回大数，避免空链接抢最短。"""
    from urllib.parse import urlparse
    raw = (url or "").strip()
    if not raw:
        return 10**6
    if "://" not in raw:
        raw = "https://" + raw
    try:
        path = urlparse(raw).path or ""
    except Exception:
        return 10**6
    return len(path.rstrip("/"))


def _lead_registrable_domains(lead: dict) -> set:
    found = set()
    for key in ("官网", "website", "搜索来源", "url"):
        domain = _registrable_domain(str((lead or {}).get(key) or ""))
        if domain:
            found.add(domain)
    return found


def _company_match_key(value: str) -> str:
    return "".join(str(value or "").split()).casefold()


def _drop_excluded_search_leads(new_leads: list) -> list:
    """搜索入池时按排除名单的公司名或域名跳过。表不存在则不拦截。"""
    try:
        from app import business
        rows = business.list_exclusions()
    except Exception as e:
        print(f"[leads] 读取排除名单失败，本轮不拦截: {e}")
        return new_leads
    names = set()
    domains = set()
    for row in rows or []:
        name = _company_match_key(row.get("company"))
        if name:
            names.add(name)
        domain = _registrable_domain(row.get("domain") or "")
        if domain:
            domains.add(domain)
    if not names and not domains:
        return new_leads
    kept = []
    for lead in new_leads:
        name = _company_match_key(lead.get("company_name"))
        domain = _registrable_domain(lead.get("website") or "")
        if (name and name in names) or (domain and domain in domains):
            continue
        kept.append(lead)
    return kept


def _dedup_with_existing_leads(new_leads: list, existing_leads: list) -> list:
    """与飞书线索表中已有线索按注册域名去重，返回还没入库的新线索。"""
    existing_domains = set()
    for lead in existing_leads:
        existing_domains.update(_lead_registrable_domains(lead))
    deduped = []
    for lead in new_leads:
        domain = _registrable_domain(lead.get("website") or "")
        if domain and domain in existing_domains:
            continue
        deduped.append(lead)
    return deduped


def _drop_duplicate_domain_leads(new_leads: list, existing_leads: list):
    """写库前再扫一遍。已入库记录和本批合在一起按注册域名分组。

    同域名只留 record_id 最早的一条。没有 record_id 的新线索排在已入库记录之后，
    record_id 相同则已入库的优先。落选的新线索不写库。算不出域名的新线索照常保留。
    返回 (kept, dropped_count)。
    """
    groups = {}
    seq = 0
    for lead in existing_leads or []:
        rid = str(lead.get("record_id") or lead.get("_record_id") or "").strip()
        for domain in _lead_registrable_domains(lead):
            groups.setdefault(domain, []).append((rid, 0, seq, None))
            seq += 1
    for index, lead in enumerate(new_leads or []):
        domain = _registrable_domain(lead.get("website") or "")
        if not domain:
            continue
        groups.setdefault(domain, []).append(("", 1, index, lead))
    drop_indexes = set()
    for items in groups.values():
        items.sort(key=lambda item: (item[0] == "", item[0], item[1], item[2]))
        for _rid, is_new, index, _lead in items[1:]:
            if is_new:
                drop_indexes.add(index)
    kept = []
    for index, lead in enumerate(new_leads or []):
        if index in drop_indexes:
            continue
        kept.append(lead)
    dropped = len(drop_indexes)
    print(f"[search] 域名重复丢弃 {dropped} 条")
    return kept, dropped


def _build_custom_deep_queries(base_queries: list):
    """custom 校准轮的深度兜底：从本轮 query 中抽取国家，围绕同一批国家用更宽的买家意图词扩展，
    保证兜底仍在本轮主题（国家/采购方）内，而不是退回默认词池。"""
    import re
    neg = f"{_COMPETITOR_SITE_SUFFIX} {_SECONDHAND_SUFFIX}"
    countries = []
    for q in base_queries:
        # 去掉 -site/-引号 等后按词比对国家表（含多词国家 Czech Republic）
        plain = re.sub(r'-\S+', ' ', q).replace('"', ' ')
        for c in _SEARCH_COUNTRIES.keys():
            if c not in countries and re.search(rf"\b{re.escape(c)}\b", plain, flags=re.I):
                countries.append(c)
    if not countries:
        return []
    broad_terms = [
        "veterinary equipment distributor",
        "animal health products distributor",
        "veterinary clinic equipment supplier",
        "animal hospital equipment supplier",
    ]
    out = [f"{t} {c} {neg}" for c in countries for t in broad_terms]
    return out[:12]


def _build_deep_search_queries(remaining_queries):
    """首轮最多消费打乱后的前 25 条。兜底用没跑到的同批词，最多 10 条。
    这些词在主词池里已经带过负词，这里不再追加。"""
    return [q for q in (remaining_queries or []) if str(q).strip()][:10]


def _bare_search_term(query: str) -> str:
    """去掉系统追加的竞品站点和二手负词，留下原搜索词。"""
    suffix = f" {_COMPETITOR_SITE_SUFFIX} {_SECONDHAND_SUFFIX}"
    if query.endswith(suffix):
        return query[:-len(suffix)]
    return query


def _search_log_dir() -> str:
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")


class _SearchTaskLog:
    """一次搜索任务一个文件。每个词写完立刻落盘，批末再把新线索数填回去。"""

    def __init__(self, started_at, t0, term_count: int, batch_count: int):
        self.started_at = started_at
        self.t0 = t0
        self.term_count = term_count
        self.batch_count = batch_count
        self.serp_http = 0
        self.words = []
        self.done = False
        self.summary = ""
        os.makedirs(_search_log_dir(), exist_ok=True)
        stamp = started_at.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(_search_log_dir(), f"search_{stamp}.log")
        n = 2
        while os.path.exists(path):
            path = os.path.join(_search_log_dir(), f"search_{stamp}_{n}.log")
            n += 1
        self.path = path
        print(f"[search] 日志 {self.path}")

    def add_word(self, name: str, raw: int, junk: int, kept: int):
        self.words.append({
            "name": name, "raw": raw, "junk": junk, "kept": kept, "new": 0,
        })
        self._flush()

    def finish(self, diag: dict, new_by_query: dict, existing_dedup: int,
               written_count: int, new_total: int, domain_dropped: int = 0):
        if self.done:
            return
        for word in self.words:
            word["new"] = int(new_by_query.get(word["name"], 0))
        diag = diag or {}
        raw_sum = sum(w["raw"] for w in self.words)
        junk_sum = sum(w["junk"] for w in self.words)
        kept_sum = sum(w["kept"] for w in self.words)
        valid = int(diag.get("valid_leads") or 0)
        elapsed = time.monotonic() - self.t0
        batch_no = 1
        n_words = self.term_count
        self.summary = (
            f"\n--- 第 {batch_no} 批汇总 ---\n"
            f"原始 {raw_sum}\n"
            f"聚合站过滤丢 {junk_sum}\n"
            f"批内网址去重后 {kept_sum}\n"
            f"抽不出公司名 {int(diag.get('no_name_dropped') or 0)} / "
            f"像搜索词 {int(diag.get('phrase_dropped') or 0)} / "
            f"同名 {int(diag.get('dup_name_dropped') or 0)}\n"
            f"政府教育 {int(diag.get('gov_dropped') or 0)} / "
            f"卖家页 {int(diag.get('seller_dropped') or 0)} / "
            f"平台 {int(diag.get('platform_dropped') or 0)} / "
            f"二手 {int(diag.get('secondhand_dropped') or 0)} / "
            f"工厂 {int(diag.get('manufacturer_dropped') or 0)} / "
            f"非公司标题 {int(diag.get('non_company_dropped') or 0)} / "
            f"脏名 {int(diag.get('dirty_dropped') or 0)}\n"
            f"有效线索 {valid} / 新线索 {new_total}\n"
            f"\n--- 全局汇总 ---\n"
            f"总耗时 {elapsed:.1f} 秒\n"
            f"SerpAPI 请求 {self.serp_http}\n"
            f"原始 {raw_sum} / 聚合站过滤后 {raw_sum - junk_sum} / 全局唯一网址 {kept_sum}\n"
            f"有效线索 {valid} / 写入 {written_count} / 已有线索去重 {existing_dedup}\n"
            f"域名重复丢弃 {int(domain_dropped or 0)} 条\n"
        )
        self._batch_title_words = n_words
        self.done = True
        self._flush()

    def _text(self) -> str:
        n_words = self.term_count
        lines = [
            f"=== 搜索任务 {self.started_at.strftime('%Y-%m-%d %H:%M:%S')} ===\n",
            f"词数 {n_words}，批数 {self.batch_count}\n",
            "\n",
            f"--- 第 1 批（{n_words} 词）---\n",
        ]
        for word in self.words:
            lines.append(f"[词] {word['name']}\n")
            lines.append(
                f"  原始 {word['raw']} / 聚合站过滤 {word['junk']} / "
                f"网址去重后 {word['kept']} / 新线索 {word['new']}\n"
            )
        if self.summary:
            lines.append(self.summary)
        return "".join(lines)

    def _flush(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(self._text())


def _open_search_task_log(term_count: int, batch_count: int = 1):
    global _search_task_log, _search_task_started_at, _search_task_t0
    if _search_task_log is not None:
        return _search_task_log
    started = _search_task_started_at or datetime.now(timezone(timedelta(hours=8)))
    t0 = _search_task_t0 if _search_task_t0 is not None else time.monotonic()
    _search_task_log = _SearchTaskLog(started, t0, term_count, batch_count)
    _search_task_log._flush()
    return _search_task_log


def _log_search_word(name: str, added):
    if _search_task_log is None:
        return
    stats = _lead_search_diag.get("last_query_stats") or {}
    kept = 0 if added is None else added
    _search_task_log.add_word(
        name, int(stats.get("raw") or 0), int(stats.get("junk") or 0), kept)


def _finish_search_task_log(raw_leads, new_leads, written_leads, dedup_done=False,
                            domain_dropped=0):
    """新线索按 source_query 算回第一个词。新线索 = 有效线索 − 已有线索去重 − 域名重复丢弃。"""
    global _search_task_log
    log = _search_task_log
    if log is None or log.done:
        return
    try:
        new_counts = {}
        if dedup_done:
            for lead in new_leads or []:
                name = lead.get("source_query") or ""
                new_counts[name] = new_counts.get(name, 0) + 1
        written = [lead for lead in (written_leads or []) if lead.get("_record_id")]
        domain_dropped = int(domain_dropped or 0)
        existing = 0
        if dedup_done:
            existing = max(0, len(raw_leads or []) - len(new_leads or []) - domain_dropped)
        diag = getattr(raw_leads, "_search_diag", None) or {}
        valid = int(diag.get("valid_leads") or 0)
        new_total = max(0, valid - existing - domain_dropped) if dedup_done else 0
        log.finish(diag, new_counts, existing, len(written), new_total, domain_dropped)
    except Exception as exc:
        print(f"[search] 写搜索日志失败: {exc}")
    finally:
        _search_task_log = None


class _DiagList(list):
    """list 子类：行为与普通 list 完全一致（append/sort/切片/len 皆可用），
    但额外允许挂自定义属性。内置 list 无 __dict__，不能直接 leads._search_diag=...。"""


def _run_lead_search(max_results: int = 30, custom_queries: Optional[list] = None,
                     market_code=None, query_cap: Optional[int] = None) -> list:
    """执行主动搜索核心逻辑，返回结构化线索列表。
    custom_queries：管理员显式指定的原始搜索词（用于轮换国家/产品线/意图词做分布校准），
    非空时完全替代默认 query 池（仍统一追加竞品/二手负词）。
    诊断计数挂在返回列表对象的 _search_diag 属性上（_DiagList 支持自定义属性）。"""
    queries = _build_search_queries(custom_queries=custom_queries, market_code=market_code,
                                   cap=query_cap)
    search_locale = _search_locale(market_code)
    all_raw = []  # [{title, url, snippet}]
    used_queries = []  # 实际执行过的 query（逐个 append，真实反映轮次；不按配额预填）
    seen_urls = set()
    empty_rounds = 0  # 连续空结果轮次，用于判断是否被搜索引擎限流
    # 一词 = 一次 SerpAPI 请求（1 credit），与返回条数无关；词量上限 50。
    # query_cap 是管理员设置的本轮词量上限（0/None=跑满词池）。
    max_queries = min(len(queries), 50, (query_cap or 50))
    _open_search_task_log(max_queries, 1)
    gap = 0.3
    deep_search_triggered = False
    try:
        _lead_search_job["total_queries"] = max_queries
        _lead_search_job["done_queries"] = 0
        _lead_search_job["phase"] = _market_phase(market_code, "正在全网搜索信号…")
    except Exception:
        pass
    # 熔断/免费回退/硬超时控制
    import time as _st
    search_started_at = _st.monotonic()
    hard_deadline = search_started_at + 2700.0     # 验证期间 45 分钟。第二页偶发超时，5 分钟不够跑完 25 个词
    free_mode = _brave_breaker.get("open", False)  # 开局即熔断 → 直接走受限免费回退
    breaker_event = _brave_breaker.get("reason", "") if free_mode else ""
    free_queries_used = 0
    # 免费回退 30 秒总预算起点：开局已熔断则立即起算，运行中熔断时在 except 分支起算
    free_deadline = (_st.monotonic() + _FREE_FALLBACK_BUDGET_SEC) if free_mode else None
    search_aborted = False

    def _ingest(results, source_query, full_query=None):
        if not results:
            return None
        added = 0
        for r in results:
            url = (r.get("url") or "").lower().strip()
            if url and url not in seen_urls:
                seen_urls.add(url)
                r["_query"] = full_query if full_query is not None else source_query
                r["source_query"] = source_query
                all_raw.append(r)
                added += 1
        return added

    for i, query in enumerate(queries[:max_queries]):
        # 整轮硬超时：立即收工
        if _st.monotonic() > hard_deadline:
            search_aborted = True
            print("[search] 整轮达到5分钟硬超时，提前结束")
            break
        try:
            _lead_search_job["done_queries"] = i + 1
        except Exception:
            pass
        used_queries.append(query)
        try:
            if free_mode:
                # 免费回退：最多 _FREE_FALLBACK_MAX_QUERIES 个词、总预算 30 秒
                if free_queries_used >= _FREE_FALLBACK_MAX_QUERIES or _st.monotonic() > free_deadline:
                    search_aborted = True
                    break
                results = _search_ddg_leads(query, timeout=6, skip_brave=True, deadline=free_deadline, locale=search_locale)
                free_queries_used += 1
            else:
                results = _search_ddg_leads(query, timeout=8, locale=search_locale)
        except (BraveBillingError, BraveRateLimitError, BraveCircuitOpenError) as be:
            # 首次欠费/限流/已熔断 → 打开熔断并切免费回退（仅给 3 词 / 30 秒短上限）
            if isinstance(be, BraveRateLimitError):
                _trip_brave_breaker("rate_limited", status=429,
                                    remaining=_brave_breaker.get("remaining"))
            elif isinstance(be, BraveBillingError):
                _trip_brave_breaker("billing", status=getattr(be, "status", 402))
            breaker_event = _brave_breaker.get("reason", "open")
            free_mode = True
            free_queries_used = 0
            free_deadline = _st.monotonic() + _FREE_FALLBACK_BUDGET_SEC
            print(f"[search] Brave 熔断({type(be).__name__})，切免费回退(≤3词/30秒)")
            continue
        bare = _bare_search_term(query)
        added = _ingest(results, source_query=bare, full_query=query)
        _log_search_word(bare, added)
        if added is None:
            empty_rounds += 1
        else:
            empty_rounds = 0
        if empty_rounds >= 5:
            break
        if not free_mode and i < max_queries - 1:
            time.sleep(gap)

    # ===== 深度搜索兜底：首轮结果太少且未熔断/未超时时，用更广泛关键词补充 =====
    # 熔断或免费回退模式下不做深搜（省免费引擎请求、避免再拖时间）
    if len(all_raw) < 5 and not free_mode and not search_aborted \
            and _st.monotonic() < hard_deadline:
        print(f"[search] 首轮结果不足({len(all_raw)}条)，启动深度搜索补充...")
        deep_search_triggered = True
        deep_queries = (_build_custom_deep_queries(custom_queries)
                        if custom_queries else _build_deep_search_queries(queries[max_queries:]))
        if not deep_queries:
            deep_queries = _build_deep_search_queries(queries[max_queries:])
        max_deep = min(len(deep_queries), 10)
        for j, dq in enumerate(deep_queries[:max_deep]):
            if _st.monotonic() > hard_deadline:
                search_aborted = True
                break
            try:
                results = _search_ddg_leads(dq, timeout=8)
            except (BraveBillingError, BraveRateLimitError, BraveCircuitOpenError) as be:
                if isinstance(be, BraveRateLimitError):
                    _trip_brave_breaker("rate_limited", status=429,
                                        remaining=_brave_breaker.get("remaining"))
                elif isinstance(be, BraveBillingError):
                    _trip_brave_breaker("billing", status=getattr(be, "status", 402))
                breaker_event = _brave_breaker.get("reason", "open")
                break
            used_queries.append(dq)
            bare_dq = _bare_search_term(dq)
            added_dq = _ingest(results, source_query=bare_dq, full_query=dq)
            _log_search_word(bare_dq, added_dq)
            if j < max_deep - 1:
                time.sleep(gap)
        if all_raw:
            print(f"[search] 深度搜索补充后原始结果{len(all_raw)}条")

    # ===== 优化1：内部去重（按公司名，保留第一条） =====
    # 先固化"真·原始结果数"：此前 all_raw 在下面被去重结果覆盖，导致 diag.raw_results 失真
    raw_count_total = len(all_raw)
    _internal_seen_companies = set()
    _no_name_drop = 0
    _phrase_drop = 0
    _dup_drop = 0
    _no_name_samples = []
    _deduped_raw = []
    for r in all_raw:
        _title = r.get("title", "")
        _url = r.get("url", "")
        # 用完整提取逻辑获取公司名（与下游保持一致）
        _tmp_info = _extract_company_info(_title, r.get("snippet", ""), url=_url)
        _company_key = (_tmp_info.get("company_name") or "").lower().strip()
        # 公司名为空或短于 2 个字符
        if not _company_key or len(_company_key) < 2:
            _no_name_drop += 1
            if len(_no_name_samples) < 10:
                _no_name_samples.append({
                    "title": (_title or "")[:300],
                    "url": (_url or "")[:500],
                    "reason": _tmp_info.get("name_fail") or "公司名为空或短于 2 个字符",
                })
            continue
        # 清洗后像搜索词
        if not _clean_company_name(_company_key):
            _phrase_drop += 1
            continue
        # 同一批里公司名重复
        if _company_key in _internal_seen_companies:
            _dup_drop += 1
            continue
        _internal_seen_companies.add(_company_key)
        _deduped_raw.append(r)
    _internal_dedup_drop = _no_name_drop + _phrase_drop + _dup_drop
    if _internal_dedup_drop > 0:
        print(f"[search] 内部去重: 原始{raw_count_total}条 → 去重后{len(_deduped_raw)}条"
              f"（抽不出公司名{_no_name_drop}，像搜索词{_phrase_drop}，同名{_dup_drop}）")
    all_raw = _deduped_raw

    # 批内第三道：同注册域名留路径最短的一条，长度相同保留先出现的
    _picked = {}
    _no_domain = []
    _domain_intra_drop = 0
    for index, r in enumerate(all_raw):
        url = r.get("url") or ""
        domain = _registrable_domain(url)
        if not domain:
            _no_domain.append((index, r))
            continue
        path_len = _url_path_len(url)
        prev = _picked.get(domain)
        if prev is None or path_len < prev[0]:
            if prev is not None:
                _domain_intra_drop += 1
            _picked[domain] = (path_len, index, r)
        else:
            _domain_intra_drop += 1
    _chosen = _no_domain + [(index, r) for _path_len, index, r in _picked.values()]
    _chosen.sort(key=lambda item: item[0])
    if _domain_intra_drop:
        print(f"[search] 批内注册域名去重: 去掉{_domain_intra_drop}条")
    all_raw = [r for _index, r in _chosen]

    # 提取公司信息（用 _DiagList，末尾挂 _search_diag 诊断属性）
    leads = _DiagList()
    seen_companies = set()
    dirty_dropped = 0  # 脏公司名（搜索词短语）被过滤的条数
    seller_dropped = 0  # 同行卖家货架页/经销商栏目页被过滤的条数
    gov_dropped = 0  # 政府/教育/官方贸易指南页被过滤的条数
    platform_dropped = 0  # B2B/电商撮合平台页被过滤的条数
    secondhand_dropped = 0  # 二手/翻新设备页被过滤的条数
    manufacturer_dropped = 0  # 工厂/制造商卖家标题被过滤的条数
    non_company_dropped = 0  # 非公司主体页面（展会联系页/活动页）被过滤的条数
    # P2 丢弃明细：每类最多保留 _DROP_SAMPLE_PER_REASON 条样本（标题+URL+命中query），
    # 搜索结束后落飞书「搜索丢弃日志」，供 IT 核对规则是否误伤、真买家是不是被错杀。
    _drop_samples = {"gov": [], "seller": [], "platform": [], "secondhand": [],
                     "manufacturer": [], "non_company": [], "dirty": []}

    def _record_drop(reason_key: str, rec: dict):
        _bucket = _drop_samples.get(reason_key)
        if _bucket is not None and len(_bucket) < _DROP_SAMPLE_PER_REASON:
            _bucket.append({
                "title": (rec.get("title", "") or "")[:200],
                "url": (rec.get("url", "") or "")[:500],
                "query": (rec.get("_query", "") or "")[:200],
            })

    # 搜索引擎名称（用于来源字段）
    engine_name = "SerpAPI"
    for r in all_raw:
        _r_url = r.get("url", "")
        _r_title = r.get("title", "")
        # 政府/军队/教育/官方贸易指南页（非买家主体），丢弃
        if _is_gov_edu_result(_r_url):
            gov_dropped += 1
            _record_drop("gov", r)
            continue
        # 电商货架/购物路径/找经销商栏目（如 /product-category/...、/distributors/）不是买家主体，丢弃
        if _is_seller_or_section_url(_r_url):
            seller_dropped += 1
            _record_drop("seller", r)
            continue
        # 标题自述为 B2B/电商撮合平台或采购门户（非单一买家），丢弃
        if _is_platform_title(_r_title):
            platform_dropped += 1
            _record_drop("platform", r)
            continue
        # 二手/翻新设备交易页，入池前直接丢弃（搜索引擎负词挡不住 "used + 插词 + equipment"）
        if _is_secondhand_result(_r_url, _r_title):
            secondhand_dropped += 1
            _record_drop("secondhand", r)
            continue
        # 工厂/制造商自述标题（同行卖家，非采购方），直接丢弃；其余制造商交由 AI 分类闸门兜底
        if _is_manufacturer_title(_r_title):
            manufacturer_dropped += 1
            _record_drop("manufacturer", r)
            continue
        # 展会联系页/活动页/目录页等非公司主体页面，丢弃
        if _is_non_company_title(_r_title):
            non_company_dropped += 1
            _record_drop("non_company", r)
            continue
        info = _extract_company_info(_r_title, r.get("snippet", ""), url=_r_url)
        if not info["company_name"] or len(info["company_name"]) < 3:
            dirty_dropped += 1
            _record_drop("dirty", r)
            continue
        # 脏公司名过滤：搜索词式短语（含冒号/import/多关键词/纯产品词）不是真实公司，直接丢弃，
        # 避免污染公海池、邮件主题与评分（如 "Brazil company: Veterinary ... import"）
        if not _clean_company_name(info["company_name"]):
            dirty_dropped += 1
            _record_drop("dirty", {"title": info.get("company_name", ""),
                                   "url": _r_url, "_query": r.get("_query", "")})
            continue
        company_key = info["company_name"].lower().strip()
        if company_key in seen_companies:
            continue
        seen_companies.add(company_key)
        # TLD 后缀兜底补国家：标题/正文没识别出国家时，用域名后缀推断（只补全，不硬过滤）
        _lead_country = info["country"] or _country_from_tld(_r_url)
        _lead_region = info["region"] or _SEARCH_COUNTRIES.get(_lead_country, "其他")
        grade = _rate_lead_quality(info)
        lead = {
            "company_name": info["company_name"],
            "country": _lead_country or "未知",
            "region": _lead_region or "其他",
            "product_demand": info["product_demand"],
            "recommended_product": _recommend_product(info["product_demand"]),
            "website": r["url"],
            "email": "",
            "phone": "",
            "whatsapp": "",
            "source": f"{engine_name}: {r.get('_query', '')[:60]}",
            "source_query": r.get("source_query") or "",
            "confidence": grade,
            "ai_suggestion": "",
            # 保留搜索命中的原始页面信息，供 Coze 判页面类型/买家类型（与飞书 搜索来源/线索标题/摘要 对应）
            "page_title": (r.get("title", "") or "")[:500],
            "page_snippet": (r.get("snippet", "") or "")[:1000],
        }
        # ===== 优化2：假线索过滤 =====
        _raw_title = r.get("title", "")
        if _is_fake_lead_title(_raw_title):
            lead["_score_penalty"] = True
            lead["score"] = 3  # 假线索直接标极低分
            lead["_fake_reason"] = "fake_title_pattern"

        # ===== 优化3：标题长度检测 =====
        if _is_long_title_product_page(_raw_title):
            lead["_score_penalty"] = True
            lead["score"] = 8  # 长标题+产品词 → 新闻稿/产品页
            lead["_long_title_reason"] = "long_title_product_page"

        # 评级/话术唯一出口：一律按分数对齐（80/60），修复"低分却给 A 级建议"
        if "score" in lead:
            lead["confidence"] = _grade_from_score(lead["score"])
        lead["ai_suggestion"] = _generate_ai_suggestion(lead)

        leads.append(lead)
        if len(leads) >= max_results:
            break

    # 按质量排序 A > B > C
    grade_order = {"A": 0, "B": 1, "C": 2}
    leads.sort(key=lambda x: grade_order.get(x.get("confidence", "C"), 3))
    _lead_search_diag["ts"] = time.time()
    print(f"[search] 搜索诊断: 查询{min(len(queries), max_queries)}轮, "
          f"原始结果{len(all_raw)}条, 脏名过滤{dirty_dropped}条, 政府/教育页过滤{gov_dropped}条, "
          f"平台页过滤{platform_dropped}条, 卖家页过滤{seller_dropped}条, "
          f"二手过滤{secondhand_dropped}条, 工厂卖家过滤{manufacturer_dropped}条, "
          f"非公司页过滤{non_company_dropped}条, "
          f"有效线索{len(leads)}条, "
          f"连续空轮次{empty_rounds}, 引擎状态={_lead_search_diag['engine_status']}, "
          f"命中引擎={_lead_search_diag['last_ok_engine'] or '无'}"
          + ("（疑似被搜索引擎限流）" if empty_rounds >= 3 and not all_raw else ""))
    try:
        leads._search_diag = {
            "queries": len(used_queries),
            "query_list": used_queries,
            "raw_count": raw_count_total,
            "internal_dedup_dropped": _internal_dedup_drop,
            "no_name_dropped": _no_name_drop,
            "phrase_dropped": _phrase_drop,
            "dup_name_dropped": _dup_drop,
            "no_name_samples": _no_name_samples,
            "raw_results": len(all_raw),
            "dirty_dropped": dirty_dropped,
            "seller_dropped": seller_dropped,
            "gov_dropped": gov_dropped,
            "platform_dropped": platform_dropped,
            "secondhand_dropped": secondhand_dropped,
            "manufacturer_dropped": manufacturer_dropped,
            "non_company_dropped": non_company_dropped,
            "valid_leads": len(leads),
            "deep_search_triggered": deep_search_triggered,
            "empty_rounds": empty_rounds,
            "engine_status": dict(_lead_search_diag["engine_status"]),
            "last_ok_engine": _lead_search_diag["last_ok_engine"],
            # Brave 熔断/免费回退可观测
            "brave_tripped": bool(free_mode),
            "brave_trip_reason": breaker_event or "",
            "free_fallback_queries": free_queries_used,
            "search_aborted": bool(search_aborted),
            # P2 丢弃明细：{原因: [{title,url,query}...]}，供落盘与误伤核对
            "drop_samples": {k: v for k, v in _drop_samples.items() if v},
        }
    except Exception as _diag_e:
        print(f"[search] 诊断信息挂载失败（不影响线索结果）: {_diag_e}")
    return leads


class LeadSearchRequest(BaseModel):
    max_results: Optional[int] = 30
    force_refresh: Optional[bool] = False
    # 仅管理员：本轮搜索词量上限（1-25；空=用词池全部词）
    query_cap: Optional[int] = None
    # 仅管理员：显式指定本轮搜索词（轮换国家/产品线/意图词做分布校准），非空时替代默认词池
    queries: Optional[list] = None
    # 仅管理员：充值后「强制跑一轮」——先复位 Brave 熔断再搜
    force_run: Optional[bool] = False
    # 校准路径仍用单个市场。空值在 normalize_market_code 里仍是土耳其。
    market: Optional[str] = None
    # 全网搜索复选框。空列表和无法识别的代码整次拒绝，不会改跑土耳其。
    markets: Optional[list] = None


@app.get("/api/leads/search/status")
async def api_leads_search_status(request: Request):
    """前端轮询：返回当前异步搜索任务的进度/结果。需登录。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    st = _lead_search_job.get("status")
    if st == "finished" and _lead_search_job.get("result") is not None:
        payload = dict(_lead_search_job["result"])
        payload["ok"] = True
        payload["status"] = "finished"
        return payload
    if st == "error":
        return {"ok": False, "status": "error",
                "message": _lead_search_job.get("error") or "搜索失败，请稍后重试"}
    # 只有真正在执行（含后台评分/补搜）才报 running；初始/空闲态必须回 idle，
    # 否则重启后 status=idle 会被误报成 running，前端永久转圈且「搜索新线索」按钮置灰。
    if not (_lead_search_job.get("running") or _search_in_progress):
        return {"ok": True, "status": "idle",
                "searching": False, "phase": "",
                "done_queries": 0, "total_queries": 0,
                "brave_breaker": dict(_brave_breaker)}
    return {
        "ok": True, "status": "running",
        "searching": _lead_search_job.get("searching", True),
        "phase": _lead_search_job.get("phase", ""),
        "done_queries": _lead_search_job.get("done_queries", 0),
        "total_queries": _lead_search_job.get("total_queries", 0),
        "brave_breaker": dict(_brave_breaker),
    }


@app.post("/api/admin/leads/reset-search")
async def api_admin_reset_search(request: Request):
    """管理员强制重置搜索状态（清除卡死的搜索锁）。未登录 401，非 admin 403。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    denied = _require_admin_user(user_info)
    if denied:
        return denied
    global _search_in_progress, _lead_search_job, _search_results_cache, _search_round
    _search_in_progress = False
    _search_round += 1
    _lead_search_job = {
        "running": False, "searching": False, "status": "idle",
        "phase": "", "done_queries": 0, "total_queries": 0,
        "result": None, "error": "", "ts": 0.0,
    }
    _search_results_cache = {"ts": 0.0, "data": None, "query": "", "total": 0, "markets_key": ""}
    return {"ok": True, "message": "搜索状态已重置，可以重新搜索"}


@app.get("/api/leads/search/markets")
async def api_leads_search_markets(request: Request):
    """全网搜索的复选框。市场身份来自主数据_市场表（已开通且启用），has_terms 标记是否已部署词表。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    if canonical_role(user_info.get("role")) not in MANAGER_ROLES:
        return JSONResponse({"ok": False, "message": "搜索仅管理员可用"}, status_code=403)
    from app.judge.markets import configured_markets
    return {"ok": True, "items": configured_markets()}


@app.post("/api/leads/search")
async def api_leads_search(request: Request, req: Optional[LeadSearchRequest] = None):
    """AI主动搜索：立即在后台启动全网搜索任务并返回（不阻塞，避免长请求被网关掐断）。
    前端随后轮询 GET /api/leads/search/status 获取进度与结果。仅管理员。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    if canonical_role(user_info.get("role")) not in MANAGER_ROLES:
        return JSONResponse({"ok": False, "message": "搜索仅管理员可用"}, status_code=403)

    from app.judge.markets import SearchMarketError, normalize_market_code, plan_search_markets
    max_results = 30
    force_refresh = False
    custom_queries = None
    query_cap = None
    if req:
        max_results = min(req.max_results or 30, 2000)
        if req.query_cap:
            query_cap = max(1, min(int(req.query_cap), 50))
        force_refresh = req.force_refresh or False
        if req.queries:
            # 自定义 query 仅管理员可用（用于分布校准），普通销售忽略此项
            if canonical_role(user_info.get("role")) not in MANAGER_ROLES:
                return JSONResponse(
                    {"ok": False, "message": "自定义搜索词仅管理员可用"}, status_code=403)
            cq = [str(q).strip() for q in req.queries if str(q).strip()]
            if cq:
                custom_queries = cq[:25]  # 上限 25，与默认轮次一致
        # 充值后强制跑：仅管理员，先复位 Brave 熔断
        if getattr(req, "force_run", False):
            if canonical_role(user_info.get("role")) not in MANAGER_ROLES:
                return JSONResponse({"ok": False, "message": "强制跑一轮仅管理员可用"}, status_code=403)
            if _brave_breaker.get("open"):
                reset_brave_breaker()

    if custom_queries is not None:
        # 校准仍按单个市场。空市场继续走原来的土耳其默认。
        market_codes = [normalize_market_code(req.market if req else None)]
    else:
        present = _request_fields_set(req) if req is not None else set()
        if req is not None and "markets" in present:
            selected = req.markets
        elif req is not None and "market" in present and str(req.market or "").strip():
            selected = [req.market]
        else:
            return JSONResponse({"ok": False, "message": "请至少选择一个市场"}, status_code=400)
        try:
            market_codes = plan_search_markets(selected)
        except SearchMarketError as exc:
            return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)
    selection_key = ",".join(market_codes)

    # 30 秒内已有结果且未强制刷新：直接命中缓存，无需启动后台任务（自定义 query 不走缓存）
    # 缓存键是这次勾选的市场组合。TR,MX 不能命中只搜过 TR 的结果。
    now = time.time()
    cached_key = str(_search_results_cache.get("markets_key") or "")
    if not force_refresh and custom_queries is None \
            and selection_key == cached_key \
            and _search_results_cache["data"] is not None \
            and now - _search_results_cache["ts"] < _SEARCH_CACHE_TTL:
        return {"ok": True, "status": "finished", "items": _search_results_cache["data"],
                "total": len(_search_results_cache["data"]), "cached": True}

    # 并发锁：上一轮（含评分+补搜）未结束则不允许重复启动
    if _search_in_progress:
        return {"ok": False, "status": "busy",
                "message": "上一轮搜索仍在进行中（含后台评分+补搜），请稍候查看进度"}

    # 初始化任务状态并启动后台线程
    global _search_round
    _search_round += 1
    round_id = _search_round
    _lead_search_job.update({
        "running": True, "searching": True, "status": "running", "round": round_id,
        "phase": _market_phase(market_codes[0], "正在全网搜索信号…"),
        "done_queries": 0, "total_queries": 0,
        "result": None, "error": "", "ts": time.time(),
    })
    threading.Thread(target=_run_lead_search_job,
                     args=(max_results,),
                     kwargs={"custom_queries": custom_queries, "round_id": round_id,
                             "market_codes": market_codes, "query_cap": query_cap},
                     daemon=True).start()
    from app.operation_log import search_log_summary
    _record_operation(user_info, "全网搜索", "", search_log_summary(selection_key))
    return {"ok": True, "status": "started",
            "message": "搜索已开始，请稍候查看结果"}


_JUDGE_VERDICTS = ("直接相关", "待确认", "不相关")
_JUDGE_ROLES = (
    "兽用设备经销商", "兽用设备制造商", "非兽用设备商", "物资与耗材商", "药品商",
    "医疗机构", "平台与目录站", "中国厂商海外站", "非目标站点", "重复记录", "中国同行", "境外同行", "境外厂商站", "无法辨析",
)


def _valid_judge_roles():
    """判型角色名单：飞书角色定义表 ∪ 代码兜底，永不窄于现状。

    主数据「角色定义」表是全系统角色标签的统一事实源；代码兜底名单保证
    表读取失败或角色改名期间，历史角色仍被认出，不误伤成「无法辨析」。
    """
    roles = []
    try:
        from app import business
        cfg = business.fetch_judge_config()
        for r in (cfg.get("判型角色") or []):
            name = str(r.get("角色名") or "").strip()
            if name:
                roles.append(name)
    except Exception as e:
        print(f"[judge-roles] 角色定义表读取失败，用代码兜底: {e}")
    out = []
    for r in list(_JUDGE_ROLES) + roles:
        if r not in out:
            out.append(r)
    return out


def _judge_role_name(key):
    """角色标识→当前角色名（判型角色表 ∪ 兜底）。表里改角色名后，判型回写与展示跟随。"""
    from app.judge.judge_v30 import role_name
    return role_name(key)


def _judge_role_verdict(key):
    """角色标识→当前判定（判型角色表 ∪ 兜底）。main.py 人工名单路径与判型引擎同源。"""
    from app.judge.judge_v30 import role_verdict
    return role_verdict(key)


def _judge_role_is(key, role):
    """按角色标识识别角色名：当前表名或兜底名任一命中即真（改名过渡期历史名仍认得）。"""
    from app.judge.judge_v30 import role_is
    return role_is(key, role)


_VERDICT_RANK = {"直接相关": 0, "待确认": 1, "不相关": 2}

def _valid_judge_verdicts():
    """判定枚举：主数据字典「信号判定」组 ∪ 代码兜底，永不窄于现状。

    改字典即改全系统判定枚举；读不到表时用内置三元组，
    判型与校验不受飞书故障影响。
    """
    verdicts = []
    try:
        from app import master_data as _md
        data, _degraded = _md.load_all()
        for r in data.get("dicts") or []:
            if str(r.get("字典类型") or "").strip() != "信号判定":
                continue
            if str(r.get("启用") or "").strip() == "否":
                continue
            name = str(r.get("值名称") or "").strip()
            if name:
                verdicts.append(name)
    except Exception as e:
        print(f"[judge-verdicts] 信号判定字典读取失败，用代码兜底: {e}")
    out = []
    for v in ("直接相关", "待确认", "不相关") + tuple(verdicts):
        if v and v not in out:
            out.append(v)
    return tuple(out)

_judge_workers = {}


def _judge_engine(market_code=None):
    """每个市场文件缓存一份判型实例。未指定时用土耳其。不读飞书配置表。"""
    from app.judge.markets import market_path, normalize_market_code
    code = normalize_market_code(market_code)
    worker = _judge_workers.get(code)
    if worker is None:
        from app.judge.judge_v30 import Judge
        worker = Judge(market_path=market_path(code))
        _judge_workers[code] = worker
    return worker


def _lead_site_urls(rec: dict) -> list:
    """官网字段可能一格多个网址（分号/换行分隔），全部拆出。"""
    for key in ("官网", "website", "搜索来源", "url"):
        value = str(rec.get(key) or "").strip()
        if not value:
            continue
        urls = [u.strip() for u in re.split(r"[;\n]+", value) if u.strip()]
        return urls
    return []


def _lead_site_url(rec: dict) -> str:
    urls = _lead_site_urls(rec)
    return urls[0] if urls else ""


def _home_url(url: str) -> str:
    from urllib.parse import urlparse
    raw = (url or "").strip()
    if raw and "://" not in raw:
        raw = "https://" + raw
    parsed = urlparse(raw)
    host = (parsed.netloc or "").strip()
    if not host:
        return ""
    scheme = parsed.scheme if parsed.scheme in ("http", "https") else "https"
    return f"{scheme}://{host}/"


def _judge_domain(home: str) -> str:
    from urllib.parse import urlparse
    host = (urlparse(home).netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _record_stored_site(rec: dict) -> str:
    """飞书「官网」的当前值。

    从表里读出的记录带「搜索来源」，「官网」就是库里的值。
    搜索刚写入的记录没有「搜索来源」，「官网」键放的是这次要抓的地址，库里的官网是空的。
    """
    if "搜索来源" in (rec or {}):
        return _tv((rec or {}).get("官网")).strip()
    return ""


def _write_judge_fields(record_id: str, verdict: str, role: str, evidence: str,
                        site: str = "", current_site: str = "",
                        company: str = "", fingerprint_country: str = "",
                        region_hits=None):
    if verdict not in _valid_judge_verdicts():
        verdict = "待确认"
    if role not in _valid_judge_roles():
        role = _judge_role_name("unidentifiable")
    fields = {
        "判型结果": verdict,
        "判型角色": role,
        "判型证据": (evidence or "")[:2000],
    }
    site = (site or "").strip()
    loaded_now = _load_lead_fields(record_id)
    imported = loaded_now is not None and _tv(loaded_now.get("来源")).strip() == "文件导入"
    stored_site = _tv(current_site).strip()
    stored_search = _tv(loaded_now.get("搜索来源") if loaded_now else "").strip()
    stored_search_multi = len(_lead_site_urls({"官网": stored_search})) > 1
    if site and (not stored_site or len(_lead_site_urls({"官网": stored_site})) > 1 or stored_search_multi):
        # 官网/搜索来源一格塞了多个网址（分号/换行）的老记录：判型已验证哪个站能打开，写回干净的那个
        fields["官网"] = site
        if imported and stored_search_multi:
            # 文件导入把 Excel 的官网串原样写进了搜索来源列，一并替换成验证过的网址
            fields["搜索来源"] = site
    company = (company or "").strip()
    if company and not (imported and _tv(loaded_now.get("公司/机构")).strip()):
        fields["公司/机构"] = company
    # 只有这次判型真的拆过页面指纹时才写地区置信。抓取失败、竞品、非目标不传 region_hits。
    if region_hits is not None:
        loaded = _load_lead_fields(record_id)
        if loaded is not None:
            assessed = assess_region(
                region_hits,
                lead_phone=_country_from_phone(_contact_text(loaded.get("电话"))),
                domain=_first_domain_country(_lead_country_urls(loaded, site, current_site)),
                tr_mark=_country_from_tr_evidence(evidence or ""),
            )
            region_update = region_fields_if_allowed(
                _tv(loaded.get("地区置信")).strip(),
                _region_needs_country(_tv(loaded.get("地区")).strip()),
                _format_lead_region(assessed["chosen"]),
                assessed["confidence"],
                True,
            )
            if imported and _tv(loaded.get("地区")).strip() and not _region_needs_country(_tv(loaded.get("地区")).strip()):
                region_update.pop("地区", None)
            fields.update(region_update)
    else:
        loaded = _load_lead_fields(record_id)
        manual = loaded is not None and str(_tv(loaded.get("地区置信")) or "").strip() == "人工确认"
        if not manual:
            fingerprinted = False
            region = _format_lead_region(fingerprint_country)
            if region and loaded is not None and _region_needs_country(_tv(loaded.get("地区")).strip()):
                if not (imported and _tv(loaded.get("地区")).strip()):
                    fields["地区"] = region
                    fingerprinted = True
            if not fingerprinted:
                _fill_unknown_region(record_id, fields, site, current_site, evidence)
    _update_leads_record(record_id, fields)


_JUDGE_FETCH_TIMEOUT = 30
_JUDGE_FETCH_RETRIES = 2
_JUDGE_FETCH_RETRY_GAP = 3
_JUDGE_DNS_RETRY_GAP = 5
_CERT_NOTE = "证书校验失败，忽略验证后打开"


def _is_ssl_cert_error(exc) -> bool:
    import ssl
    reason = getattr(exc, "reason", None)
    if isinstance(exc, ssl.SSLCertVerificationError) or isinstance(reason, ssl.SSLCertVerificationError):
        return True
    text = str(exc).lower()
    return "certificate verify failed" in text or "hostname mismatch" in text


def _is_dns_error(exc) -> bool:
    import socket
    reason = getattr(exc, "reason", None)
    if isinstance(exc, socket.gaierror) or isinstance(reason, socket.gaierror):
        return True
    text = str(exc).lower()
    return (
        "nodename nor servname" in text
        or "name or service not known" in text
        or "temporary failure in name resolution" in text
        or "no address associated with hostname" in text
    )


def _is_ssl_eof(exc) -> bool:
    """对方在 TLS 握手时主动掐断。这是拒绝，不是线路故障。"""
    import ssl
    reason = getattr(exc, "reason", None)
    if isinstance(exc, ssl.SSLEOFError) or isinstance(reason, ssl.SSLEOFError):
        return True
    text = str(exc)
    return "UNEXPECTED_EOF_WHILE_READING" in text


def _is_tls_handshake_timeout(exc) -> bool:
    text = str(exc)
    return "handshake operation timed out" in text or "_ssl.c:993" in text


def _is_retryable_technical(exc) -> bool:
    """超时、连接被拒、对方中途断开、证书错误、DNS 失败才重试。

    TLS 握手超时算技术故障。对方把握手掐断不算，那是拒绝。
    """
    import socket
    from http.client import RemoteDisconnected
    if _is_ssl_cert_error(exc) or _is_dns_error(exc):
        return True
    reason = getattr(exc, "reason", exc)
    text = str(exc).lower()
    if isinstance(exc, (TimeoutError, socket.timeout)) or isinstance(reason, (TimeoutError, socket.timeout)):
        return True
    if "timed out" in text:
        return True
    if isinstance(exc, ConnectionRefusedError) or isinstance(reason, ConnectionRefusedError):
        return True
    if "connection refused" in text:
        return True
    if isinstance(exc, (ConnectionResetError, RemoteDisconnected)) or isinstance(reason, ConnectionResetError):
        return True
    if "remote end closed" in text or "connection reset" in text:
        return True
    return False


def _http_get_unverified(url: str, timeout: int) -> str:
    """证书校验失败后的那一次。仍走抓取承诺，反爬和登录照样停。"""
    import ssl
    import urllib.request as _ur
    from app.judge.fetch_guard import fetch_once
    opener = _ur.build_opener(
        _ur.ProxyHandler({}),
        _ur.HTTPSHandler(context=ssl._create_unverified_context()),
    )
    opener.addheaders = list(_web_opener.addheaders)
    return fetch_once(opener, _request_url(url), timeout)[1]


def _judge_http_get(url: str):
    """判型用的 GET。超时 30 秒。技术故障再试 2 次。

    超时、连接被拒、对方中途断开、证书错误间隔 3 秒。
    DNS 失败间隔 5 秒。TLS 握手超时同样再试 2 次。
    反爬拦截、需登录、TLS 握手被对方掐断，直接抛出，不重试。
    证书错误先忽略验证试一次，成功则带回标记。
    返回 (html, 是否忽略了证书验证)。
    """
    from app.judge.fetch_guard import FetchRefusal
    tried_insecure = False
    last = None
    for attempt in range(_JUDGE_FETCH_RETRIES + 1):
        try:
            with _page_fetch_slot():
                return _http_get(url, timeout=_JUDGE_FETCH_TIMEOUT), False
        except FetchRefusal:
            raise
        except Exception as exc:
            last = exc
            if _is_ssl_eof(exc):
                raise FetchRefusal("antibot", "TLS 握手被拒绝")
            if _is_ssl_cert_error(exc) and not tried_insecure:
                tried_insecure = True
                try:
                    with _page_fetch_slot():
                        return _http_get_unverified(url, _JUDGE_FETCH_TIMEOUT), True
                except FetchRefusal:
                    raise
                except Exception as insecure_exc:
                    if _is_ssl_eof(insecure_exc):
                        raise FetchRefusal("antibot", "TLS 握手被拒绝")
                    last = insecure_exc
            if not _is_retryable_technical(last) or attempt >= _JUDGE_FETCH_RETRIES:
                if _is_tls_handshake_timeout(last):
                    raise RuntimeError("TLS 握手超时")
                raise last
            time.sleep(_JUDGE_DNS_RETRY_GAP if _is_dns_error(last) else _JUDGE_FETCH_RETRY_GAP)
    if _is_tls_handshake_timeout(last):
        raise RuntimeError("TLS 握手超时")
    raise last


def _with_cert_note(evidence: str, cert_bypassed: bool) -> str:
    if not cert_bypassed:
        return evidence or ""
    text = evidence or ""
    if _CERT_NOTE in text:
        return text
    return text + "（" + _CERT_NOTE + "）"


def _auto_enrich_enabled() -> bool:
    """ENABLE_AUTO_ENRICH 为 1/true/yes/on 时才在判型后自动补全。没配或其他值都关闭。"""
    return os.environ.get("ENABLE_AUTO_ENRICH", "").strip().lower() in ("1", "true", "yes", "on")


def _pick_email_from_homepage(html: str) -> str:
    """从已经抓到的首页 HTML 里正则提一个邮箱。提不到返回空，不编地址。

    多个时只留一个：本地部分含 sales，其次 info，其次 contact，其余按字母序取第一个。
    """
    if not html:
        return ""
    import html as _html_mod
    text = _html_mod.unescape(html)
    found = set(_EMAIL_RE.findall(text))
    for mm in _CF_EMAIL_RE.finditer(html):
        decoded = _decode_cf_email(mm.group(1))
        if "@" in decoded:
            found.add(decoded)
    for mm in _AT_DOT_RE.finditer(text):
        found.add(f"{mm.group(1)}@{mm.group(2)}.{mm.group(3)}")
    ranked = []
    seen = set()
    for raw in found:
        em = str(raw or "").strip().strip(".,;:)'\"").lower()
        if not em or em in seen or not _is_valid_email(em):
            continue
        if any(b in em for b in _CONTACT_EMAIL_BLOCK):
            continue
        seen.add(em)
        local = em.split("@", 1)[0]
        if "sales" in local:
            rank = 0
        elif "info" in local:
            rank = 1
        elif "contact" in local:
            rank = 2
        else:
            rank = 3
        ranked.append((rank, em))
    if not ranked:
        return ""
    ranked.sort()
    return ranked[0][1]


def _cached_lead_fields(record_id: str):
    """确认留痕优先用未过期的线索缓存，避免再打一轮单条读取。"""
    rid = str(record_id or "").strip()
    if not rid:
        return None
    cache = _leads_cache.get("data")
    ts = float(_leads_cache.get("ts") or 0)
    if cache is None or time.time() - ts >= _LEADS_CACHE_TTL:
        return None
    for item in cache:
        if str(item.get("record_id") or "") != rid:
            continue
        return {
            "公司/机构": item.get("公司机构") or item.get("公司/机构") or "",
            "跟进状态": item.get("跟进状态") or "",
            "发信次数": item.get("发信次数") or "",
        }
    return None


def _load_lead_fields(record_id: str):
    """读一条线索的飞书字段。读不到返回 None，调用方不要据此覆盖已有值。"""
    if not record_id:
        return None
    try:
        tid = _ensure_leads_table()
        resp = _feishu_api(
            "GET",
            f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}")
        record = ((resp.get("data") or {}).get("record") or {})
        if not record:
            return None
        return record.get("fields") or {}
    except Exception as e:
        print(f"[leads] 读取线索失败 {record_id}: {e}")
        return None


def _save_judge_side_email(record_id: str, rec: dict, html: str) -> str:
    """把首页里提到的邮箱写入联系邮箱。返回 filled / empty / unknown。

    已经有联系邮箱的不覆盖。读不到当前值时返回 unknown，也不写。
    与 ENABLE_AUTO_ENRICH 无关。
    """
    if "联系邮箱" in rec or "email" in rec:
        current = str(rec.get("联系邮箱") or rec.get("email") or "").strip()
    else:
        fields = _load_lead_fields(record_id)
        if fields is None:
            return "unknown"
        current = str(_tv(fields.get("联系邮箱")) or "").strip()
        rec["联系邮箱"] = current
    if current:
        return "filled"
    # 重判脚本的 dry-run 会换掉判型回写。那种跑法只统计，不把邮箱写进飞书。
    if getattr(_write_judge_fields, "__name__", "") != "_write_judge_fields":
        return "empty"
    email = _pick_email_from_homepage(html)
    if not email:
        return "empty"
    if not _update_leads_record(record_id, {"联系邮箱": email, "邮箱来源": "判型顺带提取"}):
        return "empty"
    rec["联系邮箱"] = email
    return "filled"


_AUTO_ENRICH_WORKERS = 3
_auto_enrich_queue = queue.Queue(maxsize=200)
_auto_enrich_guard = threading.Lock()
_auto_enrich_started = False
_auto_enrich_stats = {"n": 0, "ok": 0, "fail": 0, "pending": 0}


def _start_claim_enrich(record_id: str):
    """认领成功后补这一条。后台线程，不挡住认领返回。"""
    record_id = (record_id or "").strip()
    if not record_id:
        return
    threading.Thread(
        target=_run_claim_enrich, args=(record_id,),
        name="claim-enrich", daemon=True,
    ).start()


def _claim_contact_update(fields: dict, contacts: dict) -> dict:
    """认领补全只补空着的联系邮箱、电话、LinkedIn。已有值不覆盖，不写决策人。"""
    fields = fields or {}
    contacts = contacts or {}
    update = {}
    existing_email = str(_tv(fields.get("联系邮箱")) or "").strip()
    existing_phone = str(_tv(fields.get("电话")) or "").strip()
    existing_linkedin = str(_tv(fields.get("LinkedIn")) or "").strip()
    found_email = _pack_emails(contacts.get("email") or "")
    found_phone = _pack_phones(contacts.get("phone") or "")
    found_linkedin = str(contacts.get("linkedin") or "").strip()
    if found_email and not existing_email:
        update["联系邮箱"] = found_email
        page = str(contacts.get("email_page") or "").strip()
        if page:
            update["邮箱来源"] = page
    if found_phone and not existing_phone:
        update["电话"] = found_phone
    if found_linkedin and not existing_linkedin:
        update["LinkedIn"] = found_linkedin
    return update


def _claim_enrich_contacts(record_id: str, website: str) -> None:
    """认领后抓官网首页、联系页、关于页，只回写空着的邮箱、电话、LinkedIn。"""
    record_id = (record_id or "").strip()
    website = (website or "").strip()
    if not record_id or not website:
        return
    fields = _load_lead_fields(record_id)
    if fields is None:
        print(f"[enrich] 认领补全读取失败 {record_id}")
        return
    contacts = _fetch_official_site_contacts(website, "", contact_only=False)
    fields = _load_lead_fields(record_id) or fields
    update = _claim_contact_update(fields, contacts)
    if not update:
        return
    if not _update_leads_record(record_id, update):
        print(f"[enrich] 认领补全写回失败 {record_id}")
        return
    _invalidate_leads_cache()


def _run_claim_enrich(record_id: str):
    """认领后补联系邮箱、电话、LinkedIn 和地区。不写决策人，不覆盖已有联系方式。

    CLAIM_ENRICH_MOCK=1 时不访问网站，只写一份本地结果，供 staging 验收。
    """
    record_id = (record_id or "").strip()
    if not record_id:
        return
    existing_email = ""
    try:
        _update_leads_record(record_id, {"补搜状态": "轻补搜中"})
        if os.environ.get("CLAIM_ENRICH_MOCK", "").strip().lower() in ("1", "true", "yes", "on"):
            time.sleep(0.4)
            fields = _load_lead_fields(record_id) or {}
            existing_email = str(_tv(fields.get("联系邮箱")) or "").strip()
            payload = {
                "地区": "Turkey",
                "补搜状态": "已深度补全",
            }
            if not existing_email:
                payload["联系邮箱"] = "mock-buyer@example.com"
            _update_leads_record(record_id, payload)
            _invalidate_leads_cache()
            return
        fields = _load_lead_fields(record_id) or {}
        existing_email = str(_tv(fields.get("联系邮箱")) or "").strip()
        website = str(_tv(fields.get("官网")) or _tv(fields.get("搜索来源")) or "").strip()
        if website:
            _claim_enrich_contacts(record_id, website)
        fresh = _load_lead_fields(record_id) or {}
        region_update = {}
        _fill_unknown_region(
            record_id, region_update, website, website,
            str(_tv(fresh.get("判型证据")) or ""))
        email = str(_tv(fresh.get("联系邮箱")) or "").strip()
        person = str(_tv(fresh.get("决策人")) or "").strip()
        region = region_update.get("地区") or str(_tv(fresh.get("地区")) or "").strip()
        filled = bool(email or person or (region and not _region_needs_country(region)))
        payload = dict(region_update)
        payload["补搜状态"] = "已深度补全" if filled else (
            str(_tv(fresh.get("补搜状态")) or "").strip() or "已检索·未找到联系方式")
        _update_leads_record(record_id, payload)
        _invalidate_leads_cache()
    except Exception as e:
        print(f"[enrich] 认领补全失败 {record_id}: {e}")
        if not existing_email:
            try:
                fresh = _load_lead_fields(record_id) or {}
                existing_email = str(_tv(fresh.get("联系邮箱")) or "").strip()
            except Exception:
                existing_email = ""
        if existing_email:
            _update_leads_record(record_id, {"补搜状态": "已深度补全"})
        else:
            _update_leads_record(record_id, {"补搜状态": "补搜失败"})


def _enqueue_auto_enrich(record_id: str, website: str):
    """入池后的全量自动补全已停用。ENABLE_AUTO_ENRICH 仍保留，这里不再入队。

    单条补全改到认领成功后的 _start_claim_enrich。
    """
    return
    if not _auto_enrich_enabled():
        return
    if getattr(_write_judge_fields, "__name__", "") != "_write_judge_fields":
        return
    global _auto_enrich_started
    with _auto_enrich_guard:
        if not _auto_enrich_started:
            for _ in range(_AUTO_ENRICH_WORKERS):
                threading.Thread(
                    target=_auto_enrich_worker, name="auto-enrich", daemon=True
                ).start()
            _auto_enrich_started = True
        try:
            _auto_enrich_queue.put_nowait({"record_id": record_id, "website": website or ""})
        except queue.Full:
            domain = _judge_domain(website or "") or website or record_id
            print(f"[enrich] 队列已满，跳过 {domain}")
            return
        _auto_enrich_stats["pending"] += 1


def _auto_enrich_worker():
    while True:
        job = _auto_enrich_queue.get()
        ok = False
        try:
            ok = _auto_enrich_one(job)
        except Exception as e:
            domain = _judge_domain(str(job.get("website") or "")) or str(job.get("record_id") or "")
            reason = str(e).strip() or type(e).__name__
            print(f"[enrich] 补全失败 {domain}：{reason}")
            ok = False
        finally:
            with _auto_enrich_guard:
                _auto_enrich_stats["n"] += 1
                if ok:
                    _auto_enrich_stats["ok"] += 1
                else:
                    _auto_enrich_stats["fail"] += 1
                _auto_enrich_stats["pending"] -= 1
                done = _auto_enrich_stats["pending"] == 0
                if done:
                    n = _auto_enrich_stats["n"]
                    m = _auto_enrich_stats["ok"]
                    k = _auto_enrich_stats["fail"]
                    _auto_enrich_stats["n"] = 0
                    _auto_enrich_stats["ok"] = 0
                    _auto_enrich_stats["fail"] = 0
            if done:
                print(f"[enrich] 自动补全：{n} 条，成功 {m} 条，失败 {k} 条")
            _auto_enrich_queue.task_done()


def _auto_enrich_one(job: dict) -> bool:
    """只抓官网联系页并回写。单条异常在这里吃掉，返回 False。不走 api_leads_enrich。"""
    record_id = str(job.get("record_id") or "").strip()
    website = str(job.get("website") or "").strip()
    domain = _judge_domain(website) or website or record_id
    try:
        if not record_id:
            print(f"[enrich] 补全失败 {domain}：没有记录")
            return False
        if not website:
            print(f"[enrich] 补全失败 {domain}：没有官网")
            _update_leads_record(record_id, {"补搜状态": "补搜失败"})
            return False
        fields = _load_lead_fields(record_id)
        if fields is None:
            print(f"[enrich] 补全失败 {domain}：读取线索失败")
            return False
        if str(_tv(fields.get("联系邮箱")) or "").strip():
            return True
        contacts = _fetch_official_site_contacts(website, "", contact_only=True)
        if contacts.get("antibot") and not contacts.get("email"):
            print(f"[enrich] 补全失败 {domain}：官网反爬")
            _update_leads_record(record_id, {"补搜状态": "补搜失败"})
            return False
        update = {}
        if contacts.get("email"):
            update["联系邮箱"] = _pack_emails(contacts["email"])
            update["邮箱来源"] = contacts.get("email_page") or website
        if contacts.get("phone") and not str(_tv(fields.get("电话")) or "").strip():
            update["电话"] = _pack_phones(contacts["phone"])
        if contacts.get("linkedin") and not str(_tv(fields.get("LinkedIn")) or "").strip():
            update["LinkedIn"] = contacts["linkedin"]
        if contacts.get("decision_maker") and not str(_tv(fields.get("决策人")) or "").strip():
            update["决策人"] = contacts["decision_maker"]
        update["补搜状态"] = "已轻补" if update else "已检索·未找到联系方式"
        if not _update_leads_record(record_id, update):
            print(f"[enrich] 补全失败 {domain}：写回飞书失败")
            return False
        _invalidate_leads_cache()
        return True
    except Exception as e:
        reason = str(e).strip() or type(e).__name__
        print(f"[enrich] 补全失败 {domain}：{reason}")
        if record_id:
            _update_leads_record(record_id, {"补搜状态": "补搜失败"})
        return False


def _folded_company_name(name: str) -> str:
    """去全部空格后转小写。İ 保持原样，不走会把它拆成 i 加组合符的默认小写。"""
    folded = []
    for ch in str(name or ""):
        if ch.isspace():
            continue
        folded.append(ch if ch == "İ" else ch.lower())
    return "".join(folded)


def _stored_company_name(rec: dict) -> str:
    for key in ("公司/机构", "公司机构", "company_name", "company"):
        text = _tv((rec or {}).get(key)).strip()
        if text:
            return text
    return ""


def _company_fix_for_site_name(stored: str, site_name: str) -> str:
    """去空格小写后相同、字面不同时，返回页面上的 site_name。否则返回空串。"""
    site_name = (site_name or "").strip()
    if not site_name:
        return ""
    stored = (stored or "").strip()
    if stored == site_name:
        return ""
    if _folded_company_name(stored) == _folded_company_name(site_name):
        return site_name
    return ""


def _judge_one_lead(rec: dict, judge):
    """抓首页和最多 4 个产品页，判型后回写。单条失败写成待确认，不向外抛。

    反爬拦截、登录/付费墙、TLS 握手被掐断写成「未抓取」，不重试。
    超时、连接被拒、对方中途断开、证书错误、TLS 握手超时按技术故障重试，间隔 3 秒。
    DNS 失败重试 2 次，间隔 5 秒。
    """
    from app.judge.fetch_guard import FetchRefusal
    from app.judge.html_extract import find_product_links, html_to_judge_page

    record_id = str(rec.get("record_id") or rec.get("_record_id") or "").strip()
    if not record_id:
        return
    home = ""
    current_site = _record_stored_site(rec)
    company_fix = ""
    try:
        site_urls = _lead_site_urls(rec)
        home = ""
        html = ""
        cert_bypassed = False
        fetch_error = ""
        for site in site_urls:
            candidate = _home_url(site)
            if not candidate:
                continue
            try:
                page_html, page_cert = _judge_http_get(candidate)
                if (page_html or "").strip():
                    home = candidate
                    html = page_html
                    cert_bypassed = page_cert
                    break
            except Exception as site_exc:
                fetch_error = str(site_exc)
                continue
            fetch_error = "页面为空"
        if not home:
            raise RuntimeError("官网抓取失败：没有可访问的官网地址" + (("：" + fetch_error) if fetch_error else ""))
        domain = _judge_domain(home)
        from app.judge.judge_v30 import is_china_manufacturer_host
        # 角色名与判定走判型角色表合成（角色标识稳定键），与判型引擎同一份：
        # 表里改角色名/改判定后，这里的回写与排除自动跟随。
        if domain and is_china_manufacturer_host(domain):
            _write_judge_fields(record_id, _judge_role_verdict("china_overseas"),
                                _judge_role_name("china_overseas"), "中国厂商外贸站", home, current_site, company_fix)
            _apply_judge_role_exclusion(record_id, home, _judge_role_name("china_overseas"))
            return
        if domain and _is_competitor_host(domain):
            peer_key = "china_peer" if _is_china_competitor_host(domain) else "overseas_peer"
            peer_role = _judge_role_name(peer_key)
            _write_judge_fields(record_id, _judge_role_verdict(peer_key), peer_role,
                                "命中竞品名单", home, current_site, company_fix)
            _apply_judge_role_exclusion(record_id, home, peer_role)
            return
        if domain and _is_non_target_host(domain):
            _write_judge_fields(record_id, "不相关", _judge_role_name("non_target"),
                                "命中非目标名单", home, current_site, company_fix)
            _apply_judge_role_exclusion(record_id, home, _judge_role_name("non_target"))
            return

        email_state = "unknown"
        try:
            email_state = _save_judge_side_email(record_id, rec, html)
        except Exception as email_err:
            print(f"[judge] 顺带提取邮箱失败 {record_id}: {email_err}")
        home_page = html_to_judge_page(html, home)
        home_page["level"] = "home"
        pages = [home_page]
        if str(rec.get("来源") or "").strip() != "文件导入":
            company_fix = _company_fix_for_site_name(
                _stored_company_name(rec), home_page.get("site_name") or "")
        # 搜索来源页是「这条线索为什么被捞回来」的证据页（往往是产品页/分类页），
        # 比首页更有证据力。首页正文常是导航壳，设备词全在来源页里。
        # 判型管线此前只抓首页+首页发现的产品链接，来源页本身被跳过，
        # 造成西语/SPA 站首页稀薄时整条误判。这里补抓来源页（首页时自然跳过）。
        for source_url in _lead_site_urls(rec):
            if not source_url:
                continue
            from urllib.parse import urlparse as _urlparse
            _pu = _urlparse(source_url)
            if not (_pu.path or "").strip("/"):
                # 来源本身就是首页（只有域名没有路径），首页已抓过
                continue
            try:
                src_html, src_cert = _judge_http_get(source_url)
                cert_bypassed = cert_bypassed or src_cert
            except Exception as src_err:
                print(f"[judge] 搜索来源页跳过 {source_url}: {type(src_err).__name__}")
                continue
            if not (src_html or "").strip():
                continue
            src_page = html_to_judge_page(src_html, source_url)
            src_page["level"] = "product"
            pages.append(src_page)
            break
        for link in find_product_links(html, home, limit=4):
            try:
                sub, sub_cert = _judge_http_get(link)
                cert_bypassed = cert_bypassed or sub_cert
            except FetchRefusal as refusal:
                if refusal.detail == "robots.txt Disallow":
                    continue
                print(f"[judge] 产品页被拒绝，停止继续抓 {link}: {refusal.evidence}")
                _write_judge_fields(record_id, "待确认", _judge_role_name("unidentifiable"), refusal.evidence, home, current_site, company_fix)
                return
            except Exception as sub_err:
                print(f"[judge] 产品页抓取失败 {link}: {sub_err}")
                continue
            if not (sub or "").strip():
                continue
            product_page = html_to_judge_page(sub, link)
            product_page["level"] = "product"
            pages.append(product_page)
        result = judge.judge({"domain": _judge_domain(home), "pages": pages})
        verdict = result.get("verdict") or ""
        evidence = _with_cert_note(result.get("evidence") or "", cert_bypassed)
        region_hits = None
        try:
            region_hits = collect_fingerprint_hits(html, home)
        except Exception as fingerprint_err:
            print(f"[judge] 地区指纹提取失败 {record_id}: {fingerprint_err}")
        _write_judge_fields(
            record_id,
            verdict,
            result.get("role") or "",
            evidence,
            home,
            current_site,
            company_fix,
            region_hits=region_hits,
        )
        _apply_judge_role_exclusion(record_id, home, result.get("role") or "")
        if verdict not in _valid_judge_verdicts():
            verdict = "待确认"
        if verdict == "直接相关" and email_state == "empty":
            try:
                _enqueue_auto_enrich(record_id, home)
            except Exception as enrich_err:
                reason = str(enrich_err).strip() or type(enrich_err).__name__
                print(f"[enrich] 补全失败 {_judge_domain(home) or home}：{reason}")
                _update_leads_record(record_id, {"补搜状态": "补搜失败"})
    except FetchRefusal as refusal:
        print(f"[judge] 对方拒绝，未抓取 {record_id}: {refusal.evidence}")
        _write_judge_fields(record_id, "待确认", _judge_role_name("unidentifiable"), refusal.evidence, home, current_site, company_fix)
    except Exception as e:
        reason = str(e).strip() or type(e).__name__
        print(f"[judge] 线索判型失败 {record_id}: {reason}")
        _write_judge_fields(record_id, "待确认", _judge_role_name("unidentifiable"), f"官网抓取失败：{reason}", home, current_site, company_fix)


def _mark_duplicate_lead(rec: dict):
    """同域名的其余记录直接落重复，不抓页面。"""
    record_id = str(rec.get("record_id") or rec.get("_record_id") or "").strip()
    if not record_id:
        return
    website = str(rec.get("官网") or rec.get("website") or rec.get("搜索来源") or rec.get("url") or "")
    _write_judge_fields(
        record_id, "不相关", _judge_role_name("duplicate"), "同域名重复",
        _home_url(website), _record_stored_site(rec))
    _apply_judge_role_exclusion(record_id, website, _judge_role_name("duplicate"))


_judge_progress_lock = threading.Lock()
_judge_progress = {"status": "idle", "done": 0, "total": 0,
                   "run_id": 0, "started": 0.0}
_JUDGE_PROGRESS_STALE = 1800


def _judge_progress_view():
    with _judge_progress_lock:
        view = dict(_judge_progress)
    if view.get("status") == "running" \
            and time.time() - view.get("started", 0) > _JUDGE_PROGRESS_STALE:
        view = {"status": "idle", "done": 0, "total": 0, "run_id": 0, "started": 0.0}
    return view


def _judge_progress_begin(total):
    with _judge_progress_lock:
        run = _judge_progress["run_id"] = _judge_progress["run_id"] + 1
        _judge_progress.update({"status": "queued", "done": 0, "total": int(total),
                                "run_id": run, "started": time.time()})
    return run


def _judge_progress_step(run):
    with _judge_progress_lock:
        if _judge_progress.get("run_id") == run:
            _judge_progress["done"] += 1


def _judge_progress_end(run, total=None):
    with _judge_progress_lock:
        if _judge_progress.get("run_id") == run:
            if total is not None:
                _judge_progress["total"] = int(total)
            _judge_progress["status"] = "done"


@app.post("/api/leads/judge/rejudge")
async def api_leads_judge_rejudge(request: Request):
    """刷新时补判：把判型结果为空的线索交给后台重新判型。管理员以上角色。"""
    import threading as _th
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    if canonical_role(user_info.get("role")) not in ("sysadmin", "admin"):
        return JSONResponse({"ok": False, "message": "需要管理员权限"}, status_code=403)
    try:
        leads = _fetch_leads()
    except Exception as exc:
        return JSONResponse({"ok": False, "message": f"读取线索库失败：{exc}"}, status_code=502)
    def _stored_site_multi(rec: dict) -> bool:
        # 官网或搜索来源里还塞着多个网址（分号/换行）的老记录，需要重判清理
        for key in ("官网", "搜索来源"):
            value = str(rec.get(key) or "").strip()
            if value and len([u for u in re.split(r"[;\n]+", value) if u.strip()]) > 1:
                return True
        return False

    pending = [
        rec for rec in leads
        if (not str(rec.get("判型结果") or "").strip()
            or len(_lead_site_urls(rec)) > 1
            or _stored_site_multi(rec))
        and str(rec.get("record_id") or rec.get("_record_id") or "").strip()
    ]
    if not pending:
        return {"ok": True, "rejudged": 0, "message": "没有待补判的信号"}
    _start_judge_background(pending)
    return {"ok": True, "rejudged": len(pending), "message": f"开始补判 {len(pending)} 条"}

@app.get("/api/leads/judge/status")
async def api_leads_judge_status(request: Request):
    """前端轮询：批量导入后后台判型的实时进度。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    view = _judge_progress_view()
    view["ok"] = True
    return view


def judge_new_leads(lead_records, market_code=None):
    """并发判型一批新线索。同注册域名只判第一条，其余直接标重复记录。同时最多 5 条。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    records = [
        r for r in (lead_records or [])
        if str(r.get("record_id") or r.get("_record_id") or "").strip()
    ]
    if not records:
        return
    seen_domains = set()
    to_judge = []
    for rec in records:
        domain = _registrable_domain(
            str(rec.get("官网") or rec.get("website") or rec.get("搜索来源") or rec.get("url") or "")
        )
        if domain and domain in seen_domains:
            _mark_duplicate_lead(rec)
            continue
        if domain:
            seen_domains.add(domain)
        to_judge.append(rec)
    if not to_judge:
        _invalidate_leads_cache()
        run = _judge_progress_begin(0)
        _judge_progress_end(run)
        return
    judge = _judge_engine(market_code)
    run = _judge_progress_begin(len(to_judge))
    with _judge_progress_lock:
        _judge_progress.update({"status": "running"})
    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = [pool.submit(_judge_one_lead, rec, judge) for rec in to_judge]
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as e:
                print(f"[judge] 判型线程异常: {e}")
            _judge_progress_step(run)
    _invalidate_leads_cache()
    _judge_progress_end(run)


def _start_judge_background(lead_records, market_code=None):
    """搜索写库后后台判型，不阻塞搜索返回。未指定市场时用土耳其配置。"""
    records = list(lead_records or [])
    if not records:
        return
    threading.Thread(
        target=judge_new_leads, args=(records,),
        kwargs={"market_code": market_code}, daemon=True).start()


def _store_searched_leads(raw_leads, market_code, prior_leads, round_id):
    """去重并写入。后面的市场同时避开库里的线索和本轮前面刚写入的线索。

    同一个网站只留一条。新线索用这个市场自己的判型文件。
    """
    search_diag = getattr(raw_leads, "_search_diag", None) or {}
    _lead_search_job["searching"] = False
    _lead_search_job["phase"] = _market_phase(market_code, "正在去重、评分并写入线索表…")
    if search_diag.get("drop_samples"):
        threading.Thread(
            target=_persist_drop_logs, args=(search_diag, round_id),
            daemon=True).start()
    try:
        existing_leads = _fetch_leads(force_refresh=True)
    except Exception:
        existing_leads = []
    existing_leads = list(existing_leads) + list(prior_leads or [])
    new_leads = _drop_excluded_search_leads(raw_leads)
    new_leads = _dedup_with_existing_leads(new_leads, existing_leads)
    new_leads, domain_dropped = _drop_duplicate_domain_leads(new_leads, existing_leads)
    tid = _ensure_leads_table()
    now_iso = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    leads_with_record_ids = []
    company_count = 0
    for lead in new_leads:
        _pt_init = _rule_guess_page_type(
            lead.get("website", ""), lead.get("page_title", ""), lead.get("page_snippet", ""))
        _bt_init = _rule_guess_buyer_type(
            lead.get("website", ""), lead.get("page_title", ""), lead.get("page_snippet", ""))
        _pt_init, _bt_init = _apply_host_page_override(
            _pt_init, _bt_init, lead.get("website", ""))
        if _pt_init == "company":
            company_count += 1
        lead["入池时间"] = now_iso
        fields = {
            "线索标题": f"{lead.get('company_name', '')}（{lead.get('country', '')}）",
            "商机类型": "渠道动态",
            "公司/机构": lead.get("company_name", ""),
            "摘要": (lead.get("ai_suggestion", "") or "")[:2000],
            "来源": lead.get("source", "DuckDuckGo搜索")[:200],
            "搜索来源": lead.get("website", ""),
            "地区": lead.get("country", "") or "未知",
            "发布日期": now_iso[:10],
            "认领状态": "未认领",
            "认领人": "",
            "认领时间": "",
            "状态": "跟进中",
            "联系邮箱": "",
            "跟进备注": "",
            "邮箱来源": "",
            "补搜状态": "未补搜",
            "官网": "",
            "行业": "",
            "邮箱格式": "",
            "决策人": "",
            "LinkedIn": "",
            "进口记录": "",
            "入池时间": now_iso,
            "页面类型": _pt_init,
            "买家类型": _bt_init,
            "电话": lead.get("phone", "") or "",
        }
        _ex_local = _local_exclude_reason(lead)
        if _ex_local:
            fields["系统排除"] = _ex_local
            lead["_system_excluded"] = _ex_local
        try:
            resp = _feishu_api(
                "POST",
                f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
                {"fields": fields})
            record_id = resp.get("data", {}).get("record", {}).get("record_id", "")
            lead["_record_id"] = record_id
            leads_with_record_ids.append(lead)
        except Exception as we:
            print(f"[search] 写入线索表失败: {we}")
    _invalidate_leads_cache()
    _start_judge_background([
        {
            "record_id": lead.get("_record_id"),
            "官网": lead.get("website") or "",
            "联系邮箱": "",
            "公司/机构": lead.get("company_name") or "",
        }
        for lead in leads_with_record_ids if lead.get("_record_id")
    ], market_code=market_code)
    return {
        "new_leads": new_leads,
        "domain_dropped": domain_dropped,
        "written": leads_with_record_ids,
        "company_count": company_count,
        "diag": search_diag,
    }


def _merge_search_diags(diags):
    """多市场合成一份诊断。空结果原因看整轮，不看最后一个市场。"""
    rows = [item for item in diags or [] if item]
    if not rows:
        return {}
    merged = dict(rows[-1])
    merged["raw_results"] = sum(int(item.get("raw_results") or 0) for item in rows)
    merged["raw_count"] = sum(int(item.get("raw_count") or item.get("raw_results") or 0) for item in rows)
    query_list = []
    for item in rows:
        query_list.extend(item.get("query_list") or [])
    merged["query_list"] = query_list
    merged["queries"] = len(query_list) or sum(int(item.get("queries") or 0) for item in rows)
    return merged


def _run_lead_search_job(max_results: int = 30, custom_queries: Optional[list] = None,
                         round_id: int = 0, market_code=None, market_codes=None,
                         query_cap: Optional[int] = None):
    """后台执行完整搜索管线（全网搜索→去重→写入飞书→启动判型）。
    一次点击只跑一轮。勾选的市场按已排好的顺序串行，进度仍是一条。
    round_id：轮次代号，过期轮次只更新飞书、不写全局状态，避免与新轮串台。"""
    global _search_in_progress
    global _search_task_started_at, _search_task_t0

    def _current():
        return _search_round

    def _stale():
        return _current() != round_id

    _search_task_started_at = datetime.now(timezone(timedelta(hours=8)))
    _search_task_t0 = time.monotonic()
    _search_in_progress = True
    leads_with_record_ids = []
    raw_leads = []
    new_leads = []
    dedup_done = False
    domain_dropped = 0
    coze_leads = []  # 评分线程已停用，不再占用搜索锁
    try:
        if market_codes is not None:
            codes = list(market_codes)
            if not codes:
                raise RuntimeError("请至少选择一个市场")
        else:
            codes = [market_code] if market_code else [None]
        _lead_search_job["searching"] = True
        _lead_search_job["phase"] = _market_phase(codes[0] if codes else None, "正在全网搜索信号…")
        diags = []
        _company_count = 0
        _rule_finalized_count = 0
        search_diag = {}
        # 一次点击只这一轮。市场按调用方排好的顺序跑，后一个避开前面刚写入的网站。
        for code in codes:
            if _stale():
                print(f"[search] 轮次{round_id}已过期（当前{_current()}），放弃全局结果写入")
                return
            _lead_search_job["searching"] = True
            raw = _run_lead_search(
                max_results,
                custom_queries=custom_queries if len(codes) == 1 else None,
                market_code=code, query_cap=query_cap)
            if _stale():
                print(f"[search] 轮次{round_id}已过期（当前{_current()}），放弃全局结果写入")
                return
            raw_leads.extend(raw)
            stored = _store_searched_leads(raw, code, new_leads, round_id)
            dedup_done = True
            new_leads.extend(stored["new_leads"])
            leads_with_record_ids.extend(stored["written"])
            domain_dropped += int(stored["domain_dropped"] or 0)
            _company_count += int(stored["company_count"] or 0)
            diags.append(stored["diag"])
        search_diag = _merge_search_diags(diags)
        _lead_search_job["phase"] = "搜索完成，正在判型"

        # 4) （已移除）搜索后自动推送消息通知：内容与信号库重复、无差别广播、
        # 无人消费导致未读数永久积压，2026-12-25 删除；铃铛与消息表保留给审批等真实推送场景。

        # 6) 缓存结果（仅最新轮次可写，防止过期轮次覆盖新轮结果/stats）
        if _stale():
            print(f"[search] 轮次{round_id}完成前已过期，放弃结果缓存与状态写入")
            return
        _search_results_cache["data"] = new_leads
        _search_results_cache["ts"] = time.time()
        _search_results_cache["markets_key"] = ",".join(code for code in codes if code)
        _search_results_cache["market"] = _search_results_cache["markets_key"]

        # 统计
        a_count = sum(1 for l in new_leads if l.get("confidence") == "A")
        b_count = sum(1 for l in new_leads if l.get("confidence") == "B")
        c_count = sum(1 for l in new_leads if l.get("confidence") == "C")

        # 立即返回基础结果。判型在后台跑，直接相关且没有邮箱的再进自动补全。
        # 无新线索时给出真实原因，避免"假无线索"
        empty_reason = ""
        if not new_leads:
            if search_diag.get("raw_results", 0) == 0:
                es = search_diag.get("engine_status", {})
                blocked = all(("限流" in str(v) or "验证" in str(v)) for v in es.values()) if es else False
                empty_reason = ("当前免费搜索引擎对服务器IP限流，稍后可重试；"
                                "系统已在定时任务中持续补搜。" if blocked
                                else "本轮各搜索引擎均未返回可解析结果，可能临时受限，请稍后重试。")
            elif not raw_leads:
                empty_reason = "搜索到的结果均为目录页/聚合页，未能识别出真实公司，已自动过滤。"
            else:
                empty_reason = "本轮搜到的线索此前均已入库，暂无新增（已自动去重）。"
        result_payload = {
            "items": new_leads,
            "total": len(new_leads),
            "cached": False,
            "empty_reason": empty_reason,
            "diag": search_diag,
            "stats": {
                "total_found": len(raw_leads),
                "raw_count": search_diag.get("raw_count", search_diag.get("raw_results", 0)),
                "post_internal_dedup": search_diag.get("raw_results", 0),
                "internal_dedup_dropped": search_diag.get("internal_dedup_dropped", 0),
                "existing_dedup_dropped": max(0, len(raw_leads) - len(new_leads) - domain_dropped),
                "dedup_count": (search_diag.get("internal_dedup_dropped", 0)
                                + max(0, len(raw_leads) - len(new_leads) - domain_dropped)),
                "new_leads": len(new_leads),
                "company_count": _company_count,
                # 三档分流：规则已定性跳过 Coze 数 / 实际送 Coze 数（节省无效调用可追溯）
                "rule_finalized_skipped": _rule_finalized_count,
                "coze_called": len(coze_leads),
                "new_after_dedup": len(new_leads),
                "a_grade": a_count,
                "b_grade": b_count,
                "c_grade": c_count,
                "queries": search_diag.get("queries", 0),
                "query_list": search_diag.get("query_list", []),
                "deep_search_triggered": search_diag.get("deep_search_triggered", False),
                "gov_dropped": search_diag.get("gov_dropped", 0),
                "platform_dropped": search_diag.get("platform_dropped", 0),
                "secondhand_dropped": search_diag.get("secondhand_dropped", 0),
                "manufacturer_dropped": search_diag.get("manufacturer_dropped", 0),
                "seller_dropped": search_diag.get("seller_dropped", 0),
                "non_company_dropped": search_diag.get("non_company_dropped", 0),
                "dirty_dropped": search_diag.get("dirty_dropped", 0),
                "raw_results": search_diag.get("raw_count", search_diag.get("raw_results", 0)),
                "engine_status": search_diag.get("engine_status", {}),
                "last_ok_engine": search_diag.get("last_ok_engine", ""),
                "empty_rounds": search_diag.get("empty_rounds", 0),
                # Brave 熔断/免费回退可观测
                "brave_tripped": search_diag.get("brave_tripped", False),
                "brave_trip_reason": search_diag.get("brave_trip_reason", ""),
                "free_fallback_queries": search_diag.get("free_fallback_queries", 0),
                "search_aborted": search_diag.get("search_aborted", False),
            },
            "brave_breaker": dict(_brave_breaker),
            "search_time": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S"),
        }
        # 评分线程已停用，搜索锁在本函数结束时释放。判型不占这把锁。
        _search_in_progress = False
        _lead_search_job["running"] = False
        _lead_search_job["status"] = "finished"
        _lead_search_job["result"] = result_payload
        return
    except Exception as e:
        import traceback
        print(f"[search] 主动搜索失败: {e}")
        traceback.print_exc()
        if not _stale():
            _search_in_progress = False
            _lead_search_job.update({
                "running": False, "searching": False,
                "status": "error", "error": f"搜索失败：{e}"})
        return
    finally:
        _finish_search_task_log(
            raw_leads, new_leads, leads_with_record_ids, dedup_done, domain_dropped)
        # 无后台评分线程时（或搜索阶段就异常）立即释放锁；有评分线程时由其 finally 释放。
        # 过期轮次一律不动锁与全局状态（交给最新轮次管理）。
        if _stale():
            return
        if not coze_leads:
            _search_in_progress = False
            _lead_search_job["running"] = False
            if _lead_search_job.get("status") == "running":
                _lead_search_job["searching"] = False


# ============================================================
# 消息通知系统（飞书「消息通知」表 + 4个API端点）
# 门户右上角消息铃铛：未读计数、列表、标记已读、全部已读
# ============================================================
MESSAGES_TABLE_NAME = "消息通知"
MESSAGE_TYPE_OPTIONS = ("商机线索", "系统通知", "审批通知", "邮件通知")
MESSAGE_STATUS_OPTIONS = ("未读", "已读")

_messages_table_id = None
_messages_cache = {"data": None, "ts": 0.0}
_messages_fetch_lock = threading.Lock()
_MESSAGES_CACHE_TTL = 30


def _ensure_messages_table():
    """确保多维表中存在「消息通知」表，返回 table_id；不存在则自动创建。"""
    global _messages_table_id
    if _messages_table_id:
        return _messages_table_id
    if not FEISHU_ATK:
        raise RuntimeError("FEISHU_APP_TOKEN 未配置")
    resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables?page_size=100")
    for t in resp.get("data", {}).get("items", []):
        if t.get("name") == MESSAGES_TABLE_NAME:
            _messages_table_id = t.get("table_id")
            return _messages_table_id
    fields = [
        {"field_name": "消息标题", "type": 1},   # 文本（主字段）
        {"field_name": "消息类型", "type": 3,    # 单选
         "property": {"options": [{"name": n} for n in MESSAGE_TYPE_OPTIONS]}},
        {"field_name": "消息内容", "type": 1},   # 文本
        {"field_name": "接收人", "type": 1},     # 文本
        {"field_name": "已读状态", "type": 3,    # 单选
         "property": {"options": [{"name": n} for n in MESSAGE_STATUS_OPTIONS]}},
        {"field_name": "关联线索ID", "type": 1}, # 文本
        {"field_name": "创建时间", "type": 1},   # 文本
    ]
    resp = _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables",
                       {"table": {"name": MESSAGES_TABLE_NAME,
                                  "default_view_name": "消息列表",
                                  "fields": fields}})
    _messages_table_id = resp.get("data", {}).get("table_id")
    if not _messages_table_id:
        raise RuntimeError(f"创建「{MESSAGES_TABLE_NAME}」表失败: {resp}")
    print(f"[messages] 已创建飞书消息表「{MESSAGES_TABLE_NAME}」: {_messages_table_id}")
    return _messages_table_id


def _norm_message_record(rec: dict) -> dict:
    """飞书记录 -> 归一化消息字段"""
    fl = rec.get("fields", {})
    return {
        "record_id": rec.get("record_id", ""),
        "title": _tv(fl.get("消息标题")),
        "type": _tv(fl.get("消息类型")),
        "content": _tv(fl.get("消息内容")),
        "receiver": _tv(fl.get("接收人")),
        "status": _tv(fl.get("已读状态")) or "未读",
        "lead_id": _tv(fl.get("关联线索ID")),
        "created_at": _tv(fl.get("创建时间")),
    }


def _fetch_messages(force_refresh=False) -> list:
    """读取消息表全部记录（按创建时间倒序），30秒缓存。
    未读数和消息列表同时进来时只翻一页飞书。"""
    now = time.time()
    if not force_refresh and _messages_cache["data"] is not None \
            and now - _messages_cache["ts"] < _MESSAGES_CACHE_TTL:
        return list(_messages_cache["data"])
    with _messages_fetch_lock:
        now = time.time()
        if not force_refresh and _messages_cache["data"] is not None \
                and now - _messages_cache["ts"] < _MESSAGES_CACHE_TTL:
            return list(_messages_cache["data"])
        tid = _ensure_messages_table()
        items = []
        page_token = None
        while True:
            path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=500"
            if page_token:
                path += f"&page_token={page_token}"
            resp = _feishu_api("GET", path)
            data = resp.get("data", {})
            for it in data.get("items", []):
                items.append(_norm_message_record(it))
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        _messages_cache["data"] = items
        _messages_cache["ts"] = time.time()
        return list(items)


def _invalidate_messages_cache():
    with _messages_fetch_lock:
        _messages_cache["data"] = None
        _messages_cache["ts"] = 0.0


def _warmup_messages_table():
    """启动后台预热消息表"""
    try:
        _fetch_messages(force_refresh=True)
        print(f"[messages] 飞书消息表初始化完成（{len(_messages_cache['data'] or [])} 条）")
    except Exception as e:
        print(f"[messages] 飞书消息表初始化失败（接口调用时将自动重试）: {e}")


class CreateMessageRequest(BaseModel):
    title: str = ""
    type: str = "系统通知"
    content: str = ""
    receiver: str = ""
    lead_id: str = ""


@app.get("/api/messages")
async def api_messages_list(request: Request, status: str = "", type: str = ""):
    """获取消息列表，支持 ?status=unread 过滤未读、?type=商机线索 按类型过滤。需登录。

    type 支持传入单个类型（如 ?type=商机线索），也支持逗号分隔多个类型
    （如 ?type=商机线索,系统通知），用于模块内通知只拉取本模块相关消息。
    """
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    try:
        messages = _fetch_messages()
        # 按状态过滤
        if status and status.lower() == "unread":
            messages = [m for m in messages if m.get("status") == "未读"]
        # 按类型过滤（支持逗号分隔多个类型）
        if type:
            wanted_types = {t.strip() for t in type.split(",") if t.strip()}
            if wanted_types:
                messages = [m for m in messages if m.get("type") in wanted_types]
        # 按接收人过滤（"全部销售"对所有人生效，否则匹配当前用户姓名）
        my_name = user_info.get("name", "")
        filtered = []
        for m in messages:
            receiver = m.get("receiver", "")
            if not receiver or receiver == "全部销售" or receiver == "全部" or \
                    my_name in receiver or user_info.get("username", "") in receiver:
                filtered.append(m)
        return {"ok": True, "items": filtered, "total": len(filtered)}
    except Exception as e:
        print(f"[messages] 读取消息列表失败: {e}")
        return JSONResponse({"ok": False, "message": f"读取消息失败：{e}"}, status_code=502)


@app.get("/api/messages/unread-count")
async def api_messages_unread_count(request: Request, type: str = ""):
    """获取当前用户未读消息数量。需登录。

    支持 ?type=商机线索 按类型统计（模块内通知角标用），也支持逗号分隔多类型。
    """
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    try:
        messages = _fetch_messages()
        # 按类型过滤（支持逗号分隔多个类型）
        wanted_types = None
        if type:
            wanted_types = {t.strip() for t in type.split(",") if t.strip()}
        my_name = user_info.get("name", "")
        unread = 0
        for m in messages:
            if m.get("status") != "未读":
                continue
            if wanted_types and m.get("type") not in wanted_types:
                continue
            receiver = m.get("receiver", "")
            if not receiver or receiver == "全部销售" or receiver == "全部" or \
                    my_name in receiver or user_info.get("username", "") in receiver:
                unread += 1
        return {"ok": True, "count": unread}
    except Exception as e:
        print(f"[messages] 读取未读计数失败: {e}")
        return JSONResponse({"ok": False, "message": f"读取未读计数失败：{e}"}, status_code=502)


@app.put("/api/messages/{record_id}/read")
async def api_messages_mark_read(record_id: str, request: Request):
    """标记单条消息为已读。需登录。观察者只读。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    try:
        tid = _ensure_messages_table()
        _feishu_api(
            "PUT",
            f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
            {"fields": {"已读状态": "已读"}})
        _invalidate_messages_cache()
        return {"ok": True, "message": "已标记为已读"}
    except Exception as e:
        print(f"[messages] 标记已读失败（{record_id}）: {e}")
        return JSONResponse({"ok": False, "message": f"标记已读失败：{e}"}, status_code=502)


@app.post("/api/messages/read-all")
async def api_messages_read_all(request: Request):
    """标记当前用户所有消息为已读（批量更新）。需登录。观察者只读。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    try:
        messages = _fetch_messages(force_refresh=True)
        tid = _ensure_messages_table()
        my_name = user_info.get("name", "")
        updated = 0
        for m in messages:
            if m.get("status") != "未读":
                continue
            receiver = m.get("receiver", "")
            if not receiver or receiver == "全部销售" or receiver == "全部" or \
                    my_name in receiver or user_info.get("username", "") in receiver:
                try:
                    _feishu_api(
                        "PUT",
                        f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{m['record_id']}",
                        {"fields": {"已读状态": "已读"}})
                    updated += 1
                except Exception:
                    pass
        _invalidate_messages_cache()
        return {"ok": True, "message": f"已标记 {updated} 条消息为已读", "updated": updated}
    except Exception as e:
        print(f"[messages] 全部标记已读失败: {e}")
        return JSONResponse({"ok": False, "message": f"标记已读失败：{e}"}, status_code=502)


@app.post("/api/messages")
async def api_messages_create(req: CreateMessageRequest, request: Request):
    """手动创建消息通知（系统通知/审批通知等）。需登录，admin可发给指定人。观察者只读。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    title = (req.title or "").strip()
    if not title:
        return JSONResponse({"ok": False, "message": "消息标题不能为空"}, status_code=400)
    msg_type = (req.type or "系统通知").strip()
    if msg_type not in MESSAGE_TYPE_OPTIONS:
        return JSONResponse({"ok": False, "message": f"消息类型仅支持：{'/'.join(MESSAGE_TYPE_OPTIONS)}"},
                            status_code=400)
    try:
        tid = _ensure_messages_table()
        now_iso = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        fields = {
            "消息标题": title,
            "消息类型": msg_type,
            "消息内容": (req.content or "")[:2000],
            "接收人": (req.receiver or "全部销售").strip(),
            "已读状态": "未读",
            "关联线索ID": (req.lead_id or "").strip(),
            "创建时间": now_iso,
        }
        resp = _feishu_api(
            "POST",
            f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
            {"fields": fields})
        _invalidate_messages_cache()
        rec = resp.get("data", {}).get("record", {})
        return {"ok": True, "message": _norm_message_record(rec) if rec else fields}
    except Exception as e:
        print(f"[messages] 创建消息失败: {e}")
        return JSONResponse({"ok": False, "message": f"创建消息失败：{e}"}, status_code=502)

# ============================================================
# 开发信（冷邮件）：飞书「开发信记录」表 + SMTP 发信 + AI/模板生成
# ============================================================
EMAILS_TABLE_NAME = "开发信记录"
EMAIL_STATUS_OPTIONS = ("成功", "失败")
EMAIL_GEN_OPTIONS = ("AI", "模板")

_emails_table_id = None
_email_source_field_ready = False


def _settings_val(name: str, default=""):
    """读取 settings 配置，兼容 config.py 大写字段名与 main.py 兜底 Settings 小写字段名。"""
    v = getattr(settings, name, None)
    if v in (None, ""):
        v = getattr(settings, name.upper(), None)
    return v if v not in (None, "") else default


def _ensure_emails_table():
    """确保多维表中存在「开发信记录」表，返回 table_id；不存在则自动创建。"""
    global _emails_table_id
    if _emails_table_id:
        return _emails_table_id
    if not FEISHU_ATK:
        raise RuntimeError("FEISHU_APP_TOKEN 未配置")
    resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables?page_size=100")
    for t in resp.get("data", {}).get("items", []):
        if t.get("name") == EMAILS_TABLE_NAME:
            _emails_table_id = t.get("table_id")
            return _emails_table_id
    fields = [
        {"field_name": "客户公司", "type": 1},   # 文本（主字段）
        {"field_name": "收件邮箱", "type": 1},   # 文本（逗号分隔多个）
        {"field_name": "主题", "type": 1},       # 文本
        {"field_name": "正文", "type": 1},       # 文本（长文本）
        {"field_name": "发件人", "type": 1},     # 文本（实际发件邮箱/姓名+邮箱）
        {"field_name": "发送状态", "type": 3,    # 单选
         "property": {"options": [{"name": n} for n in EMAIL_STATUS_OPTIONS]}},
        {"field_name": "发送时间", "type": 1},   # 文本（北京时间）
        {"field_name": "线索record_id", "type": 1},  # 文本（关联商机线索记录）
        {"field_name": "生成方式", "type": 3,    # 单选：AI/模板
         "property": {"options": [{"name": n} for n in EMAIL_GEN_OPTIONS]}},
    ]
    resp = _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables",
                       {"table": {"name": EMAILS_TABLE_NAME,
                                  "default_view_name": "开发信列表",
                                  "fields": fields}})
    _emails_table_id = resp.get("data", {}).get("table_id")
    if not _emails_table_id:
        raise RuntimeError(f"创建「{EMAILS_TABLE_NAME}」表失败: {resp}")
    print(f"[emails] 已创建飞书开发信记录表「{EMAILS_TABLE_NAME}」: {_emails_table_id}")
    return _emails_table_id


def _ensure_email_source_field(tid: str):
    """开发信记录表补文本字段「来源」。已有则跳过，失败不阻断发信留痕。"""
    global _email_source_field_ready
    if _email_source_field_ready:
        return
    try:
        resp = _feishu_api(
            "GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields?page_size=100")
        names = {f.get("field_name", "") for f in resp.get("data", {}).get("items", [])}
        if "来源" in names:
            _email_source_field_ready = True
            return
        _feishu_api(
            "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields",
            {"field_name": "来源", "type": 1})
        _email_source_field_ready = True
    except Exception as e:
        print(f"[emails] 补「来源」字段失败: {e}")


def _record_assistant_outreach(record_id: str, recipient: str, subject: str,
                               body: str, sender_email: str = "",
                               source: str = "邮件助手", fields=None):
    """对线索写一次开发信记录，按发信规则转移跟进状态，发信次数 +1。

    来源默认「邮件助手」。邮箱客户端确认留痕传入「邮箱客户端」，发件人写调用方传入的值。
    读不到线索则整段不写。记录和计数各写一次，其中一步失败不再重试。
    返回 (计数是否写成功, 失败原因)。
    """
    if fields is None:
        fields = _load_lead_fields(record_id)
    if fields is None:
        print(f"[mails] 线索不存在，跳过发信留痕 {record_id}")
        return False, "线索不存在"
    company = str(_tv(fields.get("公司/机构")) or "").strip()
    now_bj = datetime.now(timezone(timedelta(hours=8)))
    sent_at = now_bj.strftime("%Y-%m-%d %H:%M:%S")
    sent_min = now_bj.strftime("%Y-%m-%d %H:%M")
    sender = (sender_email or "").strip()

    def write_email_record():
        try:
            tid = _ensure_emails_table()
            _ensure_email_source_field(tid)
            email_fields = {
                "客户公司": company,
                "收件邮箱": recipient,
                "主题": subject,
                "正文": body,
                "发件人": sender,
                "发送状态": "成功",
                "发送时间": sent_at,
                "线索record_id": record_id,
                "来源": source or "邮件助手",
            }
            resp = _feishu_api(
                "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
                {"fields": email_fields})
            if resp.get("code") not in (0, None):
                email_fields.pop("来源", None)
                resp = _feishu_api(
                    "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
                    {"fields": email_fields})
                if resp.get("code") not in (0, None):
                    raise RuntimeError(resp.get("msg") or "开发信记录写入失败")
        except Exception as e:
            print(f"[mails] 开发信记录落库失败（邮件已发送，{record_id}）: {e}")

    def write_lead_count():
        old_count = 0
        old_val = fields.get("发信次数")
        if old_val not in (None, ""):
            old_count = int(float(str(_tv(old_val)).strip() or 0))
        next_status = _status_on_send(_tv(fields.get("跟进状态")))
        ltid = _ensure_leads_table()
        _feishu_api(
            "PUT",
            f"/bitable/v1/apps/{FEISHU_ATK}/tables/{ltid}/records/{record_id}",
            {"fields": {
                "跟进状态": next_status,
                "发件邮箱": sender,
                "最近发信时间": sent_min,
                "发信次数": old_count + 1,
            }})
        _invalidate_leads_cache()

    email_thread = threading.Thread(target=write_email_record)
    email_thread.start()
    count_ok = True
    reason = ""
    try:
        write_lead_count()
    except Exception as e:
        count_ok = False
        reason = str(e) or "更新发信次数失败"
        print(f"[mails] 更新线索跟进字段失败（{record_id}，邮件已发送）: {e}")
    email_thread.join()
    return count_ok, reason


def _norm_email_record(rec: dict) -> dict:
    """飞书开发信记录 -> 归一化英文字段（供前端使用，另附 record_id）。"""
    fl = rec.get("fields", {})
    return {
        "record_id": rec.get("record_id", ""),
        "company_name": _tv(fl.get("客户公司")),
        "recipient_email": _tv(fl.get("收件邮箱")),
        "subject": _tv(fl.get("主题")),
        "body": _tv(fl.get("正文")),
        "sender": _tv(fl.get("发件人")),
        "status": _tv(fl.get("发送状态")) or "成功",
        "sent_at": _tv(fl.get("发送时间")),
        "lead_record_id": _tv(fl.get("线索record_id")),
        "generated_by": _tv(fl.get("生成方式")),
        "source": _tv(fl.get("来源")),
    }


def _fetch_emails() -> list:
    """读取开发信记录表全部记录（按发送时间倒序）。写入量低，直接实时查询。"""
    tid = _ensure_emails_table()
    items = []
    page_token = None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=100"
        if page_token:
            path += f"&page_token={page_token}"
        resp = _feishu_api("GET", path)
        data = resp.get("data", {})
        for it in data.get("items", []):
            items.append(_norm_email_record(it))
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
    items.sort(key=lambda x: x.get("sent_at", ""), reverse=True)
    return items


def _warmup_emails_table():
    """启动后台预热开发信记录表（自动建表），失败不影响服务启动。"""
    try:
        n = len(_fetch_emails())
        print(f"[emails] 飞书开发信记录表初始化完成（{n} 条）")
    except Exception as e:
        print(f"[emails] 飞书开发信记录表初始化失败（接口调用时将自动重试）: {e}")


# ------------------------------------------------------------
# SMTP 发信（标准库 smtplib + email.mime，SSL 465，零新依赖）
# ------------------------------------------------------------
def _split_mail_addrs(s) -> list:
    """逗号/分号分隔的收件人字符串 -> 邮箱列表。"""
    if isinstance(s, (list, tuple)):
        return [str(a).strip() for a in s if str(a).strip()]
    return [a.strip() for a in re.split(r"[;,]", s or "") if a.strip()]


def _smtp_send_mail(to_addrs, subject, body, cc=None,
                    sender_email=None, sender_password=None) -> str:
    """同步 SMTP 发信（阻塞，必须在 asyncio.to_thread 中调用）。
    支持 SSL 465 / STARTTLS 587；成功返回实际发件地址，失败抛 RuntimeError。"""
    import smtplib
    from email.mime.text import MIMEText
    from email.utils import formataddr

    to_list = _split_mail_addrs(to_addrs)
    cc_list = _split_mail_addrs(cc)
    if not to_list:
        raise RuntimeError("收件人邮箱不能为空")
    # 请求体传入 sender_email/sender_password 时以该销售邮箱登录（多销售多邮箱预留），
    # 否则用系统默认配置 settings.smtp_*。
    smtp_user = (sender_email or "").strip() or _settings_val("smtp_user", "")
    smtp_password = (sender_password or "").strip() or _settings_val("smtp_password", "")
    smtp_host = _settings_val("smtp_host", "smtp.exmail.qq.com")
    try:
        smtp_port = int(_settings_val("smtp_port", "587") or 587)
    except (TypeError, ValueError):
        smtp_port = 587
    smtp_from_name = _settings_val("smtp_from_name", "RHC Veterinary Medical")
    if not smtp_user or not smtp_password:
        raise RuntimeError("发件邮箱未配置（缺少 SMTP_USER 或 SMTP_PASSWORD/客户端授权码）")

    msg = MIMEText(body or "", "plain", "utf-8")
    msg["From"] = formataddr((smtp_from_name, smtp_user))
    msg["To"] = ", ".join(to_list)
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)
    msg["Subject"] = subject or ""
    rcpts = to_list + cc_list
    try:
        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=30) as srv:
                srv.login(smtp_user, smtp_password)
                srv.sendmail(smtp_user, rcpts, msg.as_string())
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as srv:
                srv.ehlo()
                srv.starttls()
                srv.ehlo()
                srv.login(smtp_user, smtp_password)
                srv.sendmail(smtp_user, rcpts, msg.as_string())
    except Exception as e:
        raise RuntimeError(
            f"SMTP 发信失败（{smtp_user} → {', '.join(to_list)}）：{e}")
    return smtp_user


async def send_email(to_addrs, subject, body, cc=None,
                     sender_email=None, sender_password=None) -> str:
    """异步发信。优先走 Resend（HTTPS/443，适配 Railway 封出站 SMTP 的环境）；
    未配置 RESEND_API_KEY 或显式传入销售自己的 SMTP 账号时，回退原生 SMTP。
    返回实际发件地址。"""
    # 显式传入 sender_email/password（多销售用自己邮箱登录 SMTP）时，走 SMTP
    use_personal_smtp = bool((sender_email or "").strip() and (sender_password or "").strip())
    resend_key = (os.environ.get("RESEND_API_KEY", "") or "").strip()
    if resend_key and not use_personal_smtp:
        try:
            return await asyncio.to_thread(
                _resend_send_mail, to_addrs, subject, body, cc, resend_key)
        except Exception as e:
            # Resend 失败不再回退 SMTP（Railway 下 SMTP 必然超时，只会拖30秒）；直接抛出明确错误
            print(f"[email] Resend 发信失败: {e}")
            raise RuntimeError(f"Resend 发信失败：{e}")
    return await asyncio.to_thread(
        _smtp_send_mail, to_addrs, subject, body, cc,
        sender_email, sender_password)


def _resend_send_mail(to_addrs, subject, body, cc, api_key) -> str:
    """同步走 Resend HTTPS API（443）。返回发件邮箱。Railway 等只放行443的环境可用。"""
    import json as _json
    import urllib.request as _ur
    import urllib.error as _ue
    to_list = _split_mail_addrs(to_addrs)
    cc_list = _split_mail_addrs(cc)
    if not to_list:
        raise RuntimeError("收件人邮箱不能为空")
    smtp_user = (os.environ.get("SMTP_USER", "") or "").strip()
    from_name = (os.environ.get("SMTP_FROM_NAME", "") or "").strip() or _settings_val(
        "smtp_from_name", "RHC Veterinary Medical")
    # 发件地址只认环境变量：RESEND_FROM_EMAIL > SMTP_USER > onboarding@resend.dev。
    # 不使用 settings 里的代码默认邮箱，否则未配置时到不了最后一个兜底。
    from_addr = ((os.environ.get("RESEND_FROM_EMAIL", "") or "").strip()
                 or smtp_user or "onboarding@resend.dev")
    sender = f"{from_name} <{from_addr}>"
    payload = {
        "from": sender,
        "to": to_list,
        "subject": subject or "",
        "text": body or "",
    }
    if cc_list:
        payload["cc"] = cc_list
    # Resend 沙箱/测试开关：RESEND_DRY_RUN=1 时不真实投递
    if (os.environ.get("RESEND_DRY_RUN", "").strip().lower() in ("1", "true", "yes")):
        print(f"[email] RESEND_DRY_RUN 跳过真实投递 -> {to_list} | {subject}")
        return from_addr
    req = _ur.Request(
        "https://api.resend.com/emails",
        data=_json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "rhc-marketing/1.0",
        },
        method="POST")
    try:
        with _ur.urlopen(req, timeout=20) as r:
            resp = _json.loads(r.read().decode("utf-8", "ignore") or "{}")
    except _ue.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "ignore")[:300]
        except Exception:
            pass
        raise RuntimeError(f"Resend HTTP {e.code}: {detail}")
    print(f"[email] Resend 已发送 id={resp.get('id', '')} -> {', '.join(to_list)}")
    return from_addr


# ------------------------------------------------------------
# 开发信生成：Coze 工作流优先，本地高质量英文模板兜底
# ------------------------------------------------------------
# 纯国家/地区名（不能当公司名）
_COUNTRY_NAMES_ONLY = {
    "chile", "china", "brazil", "india", "russia", "japan", "korea",
    "germany", "france", "italy", "spain", "mexico", "argentina", "colombia",
    "peru", "ecuador", "venezuela", "bolivia", "paraguay", "uruguay",
    "panama", "costa rica", "guatemala", "honduras", "nicaragua", "el salvador",
    "dominican republic", "cuba", "puerto rico", "haiti", "jamaica",
    "united states", "usa", "us", "canada", "australia", "new zealand",
    "united kingdom", "uk", "england", "scotland", "ireland", "wales",
    "netherlands", "holland", "belgium", "switzerland", "austria", "poland",
    "czech republic", "hungary", "romania", "bulgaria", "croatia", "serbia",
    "greece", "turkey", "israel", "saudi arabia", "uae", "egypt",
    "south africa", "nigeria", "kenya", "morocco", "tunisia",
    "thailand", "vietnam", "indonesia", "malaysia", "philippines", "singapore",
    "myanmar", "cambodia", "laos", "brunei", "east timor", "papua new guinea",
    "pakistan", "bangladesh", "sri lanka", "nepal", "bhutan", "maldives",
    "north america", "south america", "latin america", "europe", "asia",
    "africa", "oceania", "middle east", "central america", "caribbean",
    "southeast asia", "east asia", "south asia", "central asia",
    "home", "about", "contact", "services", "products", "solutions",
    "our distributors", "our partners", "our clients", "our suppliers",
    "our team", "our story", "our mission", "our vision",
}

def _clean_company_name(raw: str) -> str:
    """清洗脏公司名：搜索词式短语（含多关键词/冒号/import等）不当公司名用，返回空串。
    真实公司名通常是 1-4 个词的专名，常见法律后缀 Ltd/Inc/LLC/GmbH/S.A./Corp 等。"""
    if not raw:
        return ""
    name = raw.strip()
    low = name.lower().strip()
    
    # 0. 纯国家/地区名/通用导航词 → 直接拒绝
    if low in _COUNTRY_NAMES_ONLY:
        return ""
    
    # 1. 明显是搜索词/句子的特征
    bad_markers = (":", "：", " import ", " import,", " company:", " companies ",
                   " supplier", " manufacturers ", " for sale", " price", " buy ",
                   " wholesale", " distributor of", " looking for", " wanted",
                   " manufacturer of", " list of", " list:", " directory of",
                   " top 10", " top 20", " top 50", " top 100",
                   " and more", " and other", " etc.", " and beyond",
                   " in the world", " in the us", " in the uk")
    if any(m in low for m in bad_markers):
        return ""
    
    # 2. 以通用词开头且整体不像公司名的模式
    bad_starts = ("list of", "list:", "directory of", "catalog of",
                  "manufacturer of", "distributor of", "supplier of",
                  "wholesale", "importer of", "exporter of",
                  "home", "about us", "contact us", "our",
                  "welcome to", "visit our", "find a", "find your",
                  "top 10", "top 20", "top 50", "top 100",
                  "best veterinary", "leading veterinary", "top veterinary")
    if any(low.startswith(p) for p in bad_starts):
        return ""
    
    # 3. 中文整句（含多个中文且无法律后缀）多半是搜索词
    legal_suffix = ("ltd", "ltd.", "inc", "llc", "gmbh", "corp", "co.", "company", "s.a",
                    "s.a.", "sa ", "limited", "co.,", "group", "holdings", "importadora",
                    "comercio", "medical", "vet", "hospital", "clinic", "laboratorio",
                    "laboratories", "health", "healthcare", "animal", "pet", "pharm",
                    "veterinary", "pharma", "biotech", "sciences", "technologies",
                    "international", "trading",
                    "sti", "sti.", "sirketi", "a.s", "a.s.", "as", "anonim",
                    "sanayi", "san.", "ticaret", "tic.", "tic", "san")
    has_cjk = bool(re.search(r"[\u4e00-\u9fff]", name))
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", name))
    if has_cjk and cjk_count >= 4 and not any(s in low for s in legal_suffix):
        return ""
    
    # 4. 词数过多（>8）且无法律后缀，视为描述性短语。切词前先折土耳其字母，再去掉连续省略号。
    folded = _fold_turkish(name).replace("...", "")
    words = re.findall(r"[A-Za-z0-9\.]+", folded)
    if len(words) > 8 and not any(s in folded for s in legal_suffix):
        return ""
    
    # 5. 只有 1 个词、不超过 3 个字符，且这个词在导航词表里，才丢。RWD 这类品牌缩写保留。
    if (len(words) == 1 and len(low) <= 3
            and _fold_turkish(name) in _TITLE_NAV_SEGMENTS):
        return ""
    
    # 6. 纯产品/行业描述词，没有任何品牌专名
    if _is_product_phrase(name):
        return ""
    
    return name[:80]


def _build_local_cold_email(info: dict):
    """本地兜底：生成地道 B2B 英文冷邮件，返回 (subject, body)。
    结构：自我介绍（RHC=中国兽用医疗器械制造商）+ 国家/行业个性化切入
    + 针对需求产品的价值点 + 轻 CTO + 落款。"""
    company = (info.get("company_name") or "").strip()
    country = (info.get("country") or "").strip()
    product = (info.get("product") or "").strip() or "veterinary medical equipment"
    industry = (info.get("industry") or "").strip()
    decision_maker = (info.get("decision_maker") or "").strip()
    tone = (info.get("tone") or "正式").strip()
    selling_points = (info.get("selling_points") or "").strip()
    sender_name = (info.get("sender_name") or "").strip() or "Ella Chen"
    is_friendly = tone in ("友好", "friendly", "Friendly")
    is_concise = tone in ("简洁", "concise", "Concise")

    first_name = decision_maker.split()[0] if decision_maker else ""
    greeting = (f"Hi {first_name}," if first_name
                else (f"Hello {company} team," if company else "Hello,"))

    # 一句话自我介绍
    if is_friendly:
        intro = ("I'm Ella from RHC Medical, a China-based manufacturer of veterinary "
                 "medical equipment, working with clinics and distributors in over 60 countries.")
    else:
        intro = ("This is Ella from RHC Medical, a China-based manufacturer of veterinary "
                 "anesthesia, monitoring and surgical equipment, supplying clinics and "
                 "distributors worldwide.")

    # 结合客户国家/行业的个性化切入
    if country and industry:
        hook = (f"We understand the {country} veterinary market is growing quickly, and "
                f"businesses in the {industry} space like {company} are looking for "
                f"reliable equipment partners with competitive pricing.")
    elif country:
        hook = (f"We understand the {country} veterinary market is growing quickly, and "
                f"clinics and distributors there are increasingly looking for reliable, "
                f"cost-effective equipment with responsive after-sales support.")
    elif industry:
        hook = (f"As a business in the {industry} space, {company} may find a "
                f"factory-direct equipment partner with solid export experience useful.")
    else:
        hook = ("Clinics and distributors we work with value a factory-direct partner with "
                "consistent quality and responsive after-sales support.")

    # 针对需求产品的价值点（销售自定义卖点优先嵌入）
    value_parts = []
    if selling_points:
        value_parts.append(selling_points.rstrip(". "))
    value_parts.append("CE-certified quality with factory-direct pricing")
    value_parts.append("flexible MOQ and OEM/customization options")
    value_line = "; ".join(value_parts) + "."
    product_line = (f"Our {product} range is among the most requested by our partners, "
                    f"shipping with full English documentation.")

    # 轻 CTO
    if is_friendly:
        cto = ("Would it be worth sending you our latest catalog and a price list for "
               "reference?")
    else:
        cto = ("Would you be open to reviewing our product catalog and a quotation tailored "
               "to your market?")

    if is_concise:
        subject = (f"RHC {product} supply – {company}"
                   if company else f"RHC {product} supply")
        body = (
            f"{greeting}\n\n"
            f"{intro}\n\n"
            f"{value_line} {product_line}\n\n"
            f"{cto}\n\n"
            f"Best regards,\n{sender_name}\nRHC Medical"
        )
        return subject, body

    if is_friendly:
        subject = (f"A quick note on veterinary equipment supply for {company}"
                   if company else "A quick note on veterinary equipment supply")
    else:
        subject = (f"Veterinary equipment supply for {company}"
                   if company else "Veterinary anesthesia & monitoring equipment supply")
    body = (
        f"{greeting}\n\n"
        f"{intro}\n\n"
        f"{hook}\n\n"
        f"For your reference: {value_line} {product_line}\n\n"
        f"{cto}\n\n"
        f"Best regards,\n{sender_name}\nRHC Medical"
    )
    return subject, body


def _extract_email_payload(data: dict) -> dict:
    """从工作流返回中提取 subject/body。
    兼容：(a)结束节点各字段已是独立值 (b)某字段装着整份JSON字符串（含中英文 key）。"""
    def _maybe_load(v):
        if isinstance(v, str):
            s = v.strip()
            if s.startswith("{"):
                try:
                    return json.loads(s)
                except Exception:
                    return None
        return None

    # 情况b：任一字符串字段里装着整份结果 JSON
    for v in data.values():
        emb = _maybe_load(v)
        if isinstance(emb, dict) and any(
                k in emb for k in ("subject", "body", "主题", "正文", "content")):
            return {
                "subject": emb.get("subject") or emb.get("主题") or "",
                "body": emb.get("body") or emb.get("正文") or emb.get("content") or "",
            }
    # 情况a：字段已各归各位
    return {
        "subject": data.get("subject") or data.get("主题") or "",
        "body": data.get("body") or data.get("正文") or data.get("content") or "",
    }


class EmailGenerateRequest(BaseModel):
    record_id: str = ""
    company_name: str = ""
    country: str = ""
    product: str = ""
    industry: str = ""
    website: str = ""
    email_pattern: str = ""
    decision_maker: str = ""
    recipient_email: str = ""
    tone: str = "正式"          # 正式 / 友好 / 简洁
    selling_points: str = ""
    sender_name: str = ""


@app.post("/api/emails/generate")
async def api_emails_generate(req: EmailGenerateRequest, request: Request):
    """生成开发信（不落库、不发送）。Coze 工作流优先，失败自动回退本地英文模板。需JWT认证。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    info = {
        "company_name": _clean_company_name((req.company_name or "").strip()),
        "country": (req.country or "").strip(),
        "product": (req.product or "").strip(),
        "industry": (req.industry or "").strip(),
        "website": (req.website or "").strip(),
        "email_pattern": (req.email_pattern or "").strip(),
        "decision_maker": (req.decision_maker or "").strip(),
        "recipient_email": (req.recipient_email or "").strip(),
        "tone": (req.tone or "正式").strip() or "正式",
        "selling_points": (req.selling_points or "").strip(),
        "sender_name": (req.sender_name or "").strip(),
    }
    if not info["company_name"] and not (req.record_id or "").strip():
        return JSONResponse({"ok": False, "message": "缺少客户公司名称或线索 record_id"},
                            status_code=400)
    generated_by = "template"
    subject, body = "", ""
    try:
        wf_id = _settings_val("coze_email_workflow_id", "")
        pat = (_get_sales_coze_pat()
               or getattr(settings, "COZE_PAT", "") or getattr(settings, "coze_pat", "") or "")
        if wf_id and pat and (info["company_name"] or info["product"] or info["country"]):
            try:
                parameters = {
                    "company_name": info["company_name"],
                    "country": info["country"],
                    "product": info["product"],
                    "industry": info["industry"],
                    "website": info["website"],
                    "decision_maker": info["decision_maker"],
                    "recipient_email": info["recipient_email"],
                    "tone": info["tone"],
                    "selling_points": info["selling_points"],
                    "sender_name": info["sender_name"],
                }
                data = await asyncio.wait_for(
                    asyncio.to_thread(_coze_workflow_run, wf_id, parameters, 60),
                    timeout=70)
                parsed = _extract_email_payload(data)
                subject = str(parsed.get("subject") or "").strip()
                body = str(parsed.get("body") or "").strip()
                if subject and body:
                    generated_by = "AI"
                else:
                    print(f"[email] AI工作流返回缺 subject/body，回退模板: {str(data)[:200]}")
            except Exception as e:
                print(f"[email] AI开发信生成失败，回退本地模板（{info['company_name']}）: {e}")
        if generated_by != "AI":
            subject, body = _build_local_cold_email(info)
        return {"ok": True, "subject": subject, "body": body,
                "generated_by": generated_by}
    except Exception as e:
        # 兜底中的兜底：任何异常都不返回 5xx，保证前端拿到可用内容
        print(f"[email] 开发信生成异常，使用最简模板: {e}")
        try:
            subject, body = _build_local_cold_email(info)
        except Exception:
            subject = f"Veterinary equipment supply from RHC"
            body = (f"Hello,\n\nThis is Ella from RHC Medical, a China-based manufacturer "
                    f"of veterinary medical equipment. May I send you our catalog and a "
                    f"quotation?\n\nBest regards,\n"
                    f"{info['sender_name'] or 'Ella Chen'}\nRHC Medical")
        return {"ok": True, "subject": subject, "body": body,
                "generated_by": "template"}


class EmailSendRequest(BaseModel):
    record_id: str = ""
    company_name: str = ""
    recipient_email: str = ""
    cc: str = ""
    subject: str = ""
    body: str = ""
    sender_name: str = ""
    sender_email: str = ""     # 可选：用销售自己的邮箱登录 SMTP（多邮箱预留）
    sender_password: str = ""  # 可选：该邮箱的客户端授权码
    generated_by: str = ""     # 可选：AI / template（随生成结果带回）


@app.post("/api/emails/send")
async def api_emails_send(req: EmailSendRequest, request: Request):
    """真实发送开发信并落库：先发信，成功后写「开发信记录」+ 更新线索跟进字段。需JWT认证。观察者只读。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    record_id = (req.record_id or "").strip()
    company_name = (req.company_name or "").strip()
    from app.mail_address import outbound_stored_recipient
    recipient = outbound_stored_recipient(req.recipient_email or "")
    subject = (req.subject or "").strip()
    body = (req.body or "").strip()
    if not recipient:
        return JSONResponse({"ok": False, "message": "收件人邮箱不能为空"}, status_code=400)
    if not subject or not body:
        return JSONResponse({"ok": False, "message": "邮件主题和正文不能为空"}, status_code=400)

    # 1) 真实发送；失败直接返回错误，不落库
    try:
        actual_sender = await send_email(
            recipient, subject, body, cc=(req.cc or "").strip() or None,
            sender_email=(req.sender_email or "").strip() or None,
            sender_password=(req.sender_password or "").strip() or None)
    except Exception as e:
        print(f"[email] 开发信发送失败 -> {recipient}: {e}")
        return JSONResponse({"ok": False, "message": str(e)}, status_code=502)

    now_bj = datetime.now(timezone(timedelta(hours=8)))
    sent_at = now_bj.strftime("%Y-%m-%d %H:%M:%S")
    sent_min = now_bj.strftime("%Y-%m-%d %H:%M")
    sender_display = (req.sender_name or "").strip()
    sender_field = f"{sender_display} <{actual_sender}>" if sender_display else actual_sender

    # 2) 写开发信记录（生成方式：AI→AI，template→模板，缺省不写该字段）
    gen_mode = ""
    if (req.generated_by or "").strip().upper() == "AI":
        gen_mode = "AI"
    elif (req.generated_by or "").strip().lower() == "template":
        gen_mode = "模板"
    email_fields = {
        "客户公司": company_name,
        "收件邮箱": recipient,
        "主题": subject,
        "正文": body,
        "发件人": sender_field,
        "发送状态": "成功",
        "发送时间": sent_at,
        "线索record_id": record_id,
    }
    if gen_mode:
        email_fields["生成方式"] = gen_mode
    email_rec_id = ""
    try:
        tid = _ensure_emails_table()
        resp = _feishu_api(
            "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
            {"fields": email_fields})
        email_rec_id = resp.get("data", {}).get("record", {}).get("record_id", "")
    except Exception as e:
        # 邮件已真实发出，落库失败不回滚发送，仅记录日志
        print(f"[email] 开发信记录落库失败（邮件已发送）: {e}")

    # 3) 更新线索跟进字段（发信次数读不到当 0 → 1）
    sent_count = 1
    if record_id:
        try:
            ltid = _ensure_leads_table()
            old_count = 0
            current_status = ""
            try:
                rresp = _feishu_api(
                    "GET",
                    f"/bitable/v1/apps/{FEISHU_ATK}/tables/{ltid}/records/{record_id}")
                old_fields = rresp.get("data", {}).get("record", {}).get("fields", {}) or {}
                old_val = old_fields.get("发信次数")
                current_status = _tv(old_fields.get("跟进状态"))
                if old_val not in (None, ""):
                    old_count = int(float(str(_tv(old_val)).strip() or 0))
            except Exception:
                old_count = 0
            sent_count = old_count + 1
            _feishu_api(
                "PUT",
                f"/bitable/v1/apps/{FEISHU_ATK}/tables/{ltid}/records/{record_id}",
                {"fields": {
                    "跟进状态": _status_on_send(current_status),
                    "发件邮箱": actual_sender,
                    "最近发信时间": sent_min,
                    "发信次数": sent_count,
                }})
            _invalidate_leads_cache()
        except Exception as e:
            print(f"[email] 更新线索跟进字段失败（{record_id}，邮件已发送）: {e}")

    return {"ok": True, "message_id": email_rec_id, "sent_at": sent_at,
            "sent_count": sent_count, "sender_email": actual_sender}


@app.get("/api/emails")
async def api_emails_list(request: Request, record_id: str = ""):
    """开发信发信历史，可按 ?record_id= 过滤线索；按发送时间倒序。需JWT认证。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    try:
        items = _fetch_emails()
        rid = (record_id or "").strip()
        if rid:
            items = [m for m in items if m.get("lead_record_id") == rid]
        return {"ok": True, "items": items, "total": len(items)}
    except Exception as e:
        print(f"[emails] 发信历史读取失败: {e}")
        return JSONResponse({"ok": False, "message": f"发信历史读取失败：{e}"}, status_code=502)

# ============================================================
# 公海池/私海池 API + 定时搜索任务
# ============================================================

class ClaimByRecordRequest(BaseModel):
    claimer: str = ""


def _filter_public_leads(all_leads, verdict_filter: str = "all", accounts=None, username: str = "", role: str = "") -> list:
    """信号库：未认领、未被系统排除。系统管理员和管理员看全部已分配市场，其他人只看自己的负责市场。"""
    from app.account_market import lead_visible_in_signal_library
    mode = (verdict_filter or "all").strip().lower()
    if mode not in ("all", "qualified", "pending", "excluded"):
        mode = "all"
    now = datetime.now(timezone(timedelta(hours=8)))
    cutoff = (now - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    leads = []
    for ld in all_leads:
        if (ld.get("系统排除") or "").strip():
            continue
        if (ld.get("认领状态") or "").strip() != "未认领":
            continue
        pool_time = (ld.get("入池时间") or "").strip()
        # 分配制后冷却闸门退役，待反馈页上线后移除
        if False and (not pool_time or pool_time < cutoff):
            continue
        verdict = (ld.get("判型结果") or "").strip()
        if mode == "qualified" and verdict != "直接相关":
            continue
        if mode == "pending" and verdict != "待确认":
            if not (not verdict and str(ld.get("来源") or "").strip() == "文件导入"):
                continue
        if mode == "excluded" and verdict != "不相关":
            continue
        if not lead_visible_in_signal_library(ld, accounts, username, role):
            continue
        leads.append(ld)

    def _sort_key(item):
        verdict = (item.get("判型结果") or "").strip()
        try:
            score = float(item.get("综合评分") or 0)
        except (TypeError, ValueError):
            score = 0
        return (_VERDICT_RANK.get(verdict, 3), -score)

    leads.sort(key=_sort_key)
    return leads


def _import_llm_text(prompt: str) -> str:
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    base_url = os.getenv("OPENAI_BASE_URL", "").strip().rstrip("/")
    model = os.getenv("TEXT_MODEL", "").strip()
    if not api_key or not base_url or not model:
        return ""
    try:
        return _openai_chat_complete(api_key, base_url, model, prompt)
    except Exception as exc:
        print(f"[import] 模型抽取失败: {exc}")
        return ""


# ===== 图片导入（视觉模型 OCR，客户名单截图 → 文本 → 客户行） =====
_VISION_MIME = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}
_VISION_OCR_PROMPT = (
    "你是客户名单录入助手。请仔细看图，把图中所有公司/客户记录逐条转成 JSON 数组。"
    "每项包含 company, website, region, email, phone, linkedin, decision_maker 字段，没有的字段用空字符串。"
    "只提取图片里明确写出的信息，不要编造或猜测。识别表格或列表时保持行对应关系，别串行。"
    "只输出 JSON 数组，不要输出任何其他文字。"
)


def _is_image_file(filename: str) -> bool:
    name = str(filename or "").lower()
    return any(name.endswith(ext) for ext in _VISION_MIME)


def _vision_ocr(filename: str, data: bytes) -> str:
    """图片 → 视觉模型 → 文本（JSON 数组）。key 未配置时抛出友好错误。"""
    import base64
    import httpx
    api_key = os.getenv("VISION_API_KEY", "").strip()
    base_url = os.getenv("VISION_BASE_URL", "").strip().rstrip("/")
    if not base_url:
        base_url = "https://open.bigmodel.cn/api/paas/v4"
    model = os.getenv("VISION_MODEL", "").strip() or "GLM-4.6V-Flash"
    if not api_key:
        raise RuntimeError("图片导入还没开通：需要管理员配置视觉模型 API Key（VISION_API_KEY），请先用 Excel 导入")
    name = str(filename or "").lower()
    mime = next((m for ext, m in _VISION_MIME.items() if name.endswith(ext)), "image/jpeg")
    b64 = base64.b64encode(data or b"").decode("ascii")
    with httpx.Client(timeout=120) as client:
        resp = client.post(
            f"{base_url}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "model": model,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": _VISION_OCR_PROMPT},
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
                    ],
                }],
                "temperature": 0.1,
            },
        )
    if resp.status_code != 200:
        try:
            detail = str((resp.json() or {}).get("error", {}).get("message") or resp.text[:120])
        except Exception:
            detail = resp.text[:120]
        raise RuntimeError(f"视觉模型 HTTP {resp.status_code}：{detail}")
    content = resp.json()["choices"][0]["message"]["content"]
    text = str(content or "").strip()
    if not text:
        raise RuntimeError("视觉模型没有识别出内容，请改用 Excel 导入")
    return text


def _existing_lead_by_domain(leads):
    found = {}
    for lead in leads or []:
        for domain in _lead_registrable_domains(lead):
            found.setdefault(domain, lead)
    return found


def _import_host_blocked(url: str) -> bool:
    host = ""
    try:
        from urllib.parse import urlparse
        raw = url if "://" in (url or "") else "https://" + (url or "")
        host = (urlparse(raw).netloc or "").lower()
    except Exception:
        host = ""
    if not host:
        return True
    return any(mark in host for mark in _EMAIL_SKIP_HOST_KEYWORDS)


def _fetch_import_html(url: str) -> str:
    try:
        html, _cert = _judge_http_get(url)
        return html or ""
    except Exception:
        try:
            import urllib.request as _ur
            req = _ur.Request(url, headers={"User-Agent": _FIND_UA})
            with _ur.urlopen(req, timeout=8) as resp:
                return resp.read(400_000).decode("utf-8", "ignore")
        except Exception:
            return ""


def _page_title(html: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.I | re.S)
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip()[:120]


def _infer_import_website(company: str, region: str):
    """没有官网时按公司名和地区查找，打开候选页核对。返回 (url, inferred)。"""
    from app.lead_import import page_matches_company, pick_site_prompt, normalize_website
    company = (company or "").strip()
    if not company:
        return "", False
    query = company + ((" " + region.strip()) if (region or "").strip() else "")
    urls = []
    try:
        urls.extend(_search_ddg(query) or [])
    except Exception as exc:
        print(f"[import] 查找官网失败 {company}: {exc}")
    slug = re.sub(r"[^a-z0-9]+", "", company.casefold())
    if slug:
        urls.append("https://www.%s.com" % slug)
    candidates = []
    seen = set()
    for raw in urls:
        home = _home_url(normalize_website(raw) or raw)
        domain = _registrable_domain(home)
        if not home or not domain or domain in seen or _import_host_blocked(home):
            continue
        if not _real_website(home):
            continue
        seen.add(domain)
        html = _fetch_import_html(home)
        if not html:
            continue
        if page_matches_company(company, html, home):
            candidates.append({"url": home, "title": _page_title(html)})
        if len(candidates) >= 5:
            break
    if not candidates:
        return "", False
    chosen = candidates[0]["url"]
    if len(candidates) > 1:
        reply = _import_llm_text(pick_site_prompt(company, region, candidates))
        digits = re.search(r"\d+", reply or "")
        if digits:
            index = int(digits.group(0))
            if index == 0:
                return "", False
            if 1 <= index <= len(candidates):
                chosen = candidates[index - 1]["url"]
    return chosen, True


def _preview_import_row(row, existing_by_domain):
    from app.lead_import import normalize_row, normalize_website
    item = normalize_row(row)
    inferred = False
    website = normalize_website(item.get("website"))
    if website and (not _real_website(website) or _import_host_blocked(website)):
        website = ""
    if not website:
        website, inferred = _infer_import_website(item.get("company"), item.get("region"))
    item["website"] = website
    item["inferred"] = bool(inferred and website)
    item["need_website"] = not bool(website)
    domain = _registrable_domain(website)
    existing = existing_by_domain.get(domain) if domain else None
    item["duplicate"] = bool(existing)
    item["claimer"] = str((existing or {}).get("认领人") or "").strip()
    if item["duplicate"]:
        item["status"] = "重复"
    elif item["need_website"]:
        item["status"] = "待补官网"
    elif item["inferred"]:
        item["status"] = "待确认官网"
    else:
        item["status"] = "可导入"
    return item


def _import_hold_for(user_info) -> str:
    if _raw_role(user_info) == "sales":
        return str(user_info.get("username") or "").strip()
    return "admin"


def _judge_market_for_region(region: str):
    text = str(region or "")
    if "Mexico" in text or "墨西哥" in text:
        return "MX"
    if "Turkey" in text or "土耳其" in text:
        return "TR"
    return None


class ImportConfirmRequest(BaseModel):
    rows: List[Dict[str, Any]] = []


class AssignClaimerRequest(BaseModel):
    username: str = ""


_import_tasks = {}
_import_tasks_lock = threading.Lock()
_IMPORT_TASK_TTL = 30 * 60

# ===== 导入表头规则（飞书「导入表头规则」表，管理员维护） =====
HEADER_RULES_TABLE_NAME = "导入表头规则"
_header_rules_table_id = None
_header_rules_cache = {"ts": 0, "data": []}
_HEADER_RULES_CACHE_TTL = 30

VALID_HEADER_TARGETS_FALLBACK = {
    "company": "公司名", "website": "官网", "region": "地区", "email": "邮箱",
    "phone": "电话", "linkedin": "LinkedIn", "decision_maker": "决策人",
    "__custom__": "自由标签",
}


def _valid_header_targets() -> dict:
    """表格识别表头目标字段：优先取主数据字典「表格字段」组，读不到兜底内置。"""
    try:
        from app import master_data as _md
        data, _degraded = _md.load_all()
        out = {}
        for r in data.get("dicts") or []:
            if str(r.get("字典类型") or "").strip() != "表格字段":
                continue
            if str(r.get("启用") or "").strip() == "否":
                continue
            code = str(r.get("值代码") or "").strip()
            name = str(r.get("值名称") or "").strip()
            if code and name:
                out[code] = name
        if "__custom__" not in out:
            out["__custom__"] = "自由标签"
        return out or dict(VALID_HEADER_TARGETS_FALLBACK)
    except Exception:
        return dict(VALID_HEADER_TARGETS_FALLBACK)


def _ensure_header_rules_table():
    """返回「导入表头规则」表的 table_id，没有则创建。"""
    global _header_rules_table_id
    if _header_rules_table_id:
        return _header_rules_table_id
    if not FEISHU_ATK:
        raise RuntimeError("FEISHU_APP_TOKEN 未配置")
    resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables?page_size=100")
    for t in resp.get("data", {}).get("items", []):
        if t.get("name") == HEADER_RULES_TABLE_NAME:
            _header_rules_table_id = t.get("table_id")
            return _header_rules_table_id
    fields = [
        {"field_name": "表头词", "type": 1},
        {"field_name": "目标字段", "type": 1},
        {"field_name": "备注", "type": 1},
        {"field_name": "创建人", "type": 1},
        {"field_name": "创建时间", "type": 1},
    ]
    resp = _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables",
                       {"table": {"name": HEADER_RULES_TABLE_NAME,
                                  "default_view_name": "规则列表", "fields": fields}})
    _header_rules_table_id = resp.get("data", {}).get("table_id") or ""
    return _header_rules_table_id


def _fetch_header_rules(force_refresh=False):
    """读取表头规则明细列表（30 秒缓存）。返回 [{record_id, header, target, note, creator, created_at}]。"""
    now = time.time()
    if not force_refresh and _header_rules_cache["data"] and now - _header_rules_cache["ts"] < _HEADER_RULES_CACHE_TTL:
        return _header_rules_cache["data"]
    tid = _ensure_header_rules_table()
    rules = []
    page_token = ""
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records"
        if page_token:
            path += f"?page_size=200&page_token={page_token}"
        else:
            path += "?page_size=200"
        resp = _feishu_api("GET", path)
        for rec in resp.get("data", {}).get("items", []):
            f = rec.get("fields", {})
            rules.append({
                "record_id": rec.get("record_id", ""),
                "header": _header_rule_text(f.get("表头词")),
                "target": _header_rule_text(f.get("目标字段")),
                "note": _header_rule_text(f.get("备注")),
                "creator": _header_rule_text(f.get("创建人")),
                "created_at": _header_rule_text(f.get("创建时间")),
            })
        if not resp.get("data", {}).get("has_more"):
            break
        page_token = resp.get("data", {}).get("page_token", "")
    _header_rules_cache["data"] = rules
    _header_rules_cache["ts"] = time.time()
    return rules


def _header_rule_text(value):
    """飞书单元格取纯文本（可能是 [{'text':..}] 富文本）。"""
    if isinstance(value, list):
        parts = []
        for seg in value:
            if isinstance(seg, dict):
                parts.append(str(seg.get("text") or ""))
            else:
                parts.append(str(seg))
        return "".join(parts).strip()
    return str(value or "").strip()


def _header_rules_map():
    """规则映射字典：{normalize_header(表头词): 目标}。"""
    from app.lead_import import normalize_header
    mapping = {}
    for r in _fetch_header_rules():
        key = normalize_header(r["header"])
        if key and r["target"] in _valid_header_targets():
            mapping[key] = r["target"]
    return mapping


def _invalidate_header_rules_cache():
    _header_rules_cache["data"] = []
    _header_rules_cache["ts"] = 0

_IMPORT_TASK_MAX_RUNNING = 4


def _prune_import_tasks_locked():
    now = time.time()
    for tid in list(_import_tasks.keys()):
        if _import_tasks[tid]["ts"] and now - _import_tasks[tid]["ts"] > _IMPORT_TASK_TTL:
            _import_tasks.pop(tid, None)


def _import_task_public(state):
    """任务状态的对外视图：running 只给进度，done 给结果，error 给原因。"""
    view = {
        "ok": True,
        "status": state["status"],
        "phase": state["phase"],
        "detail": state["detail"],
        "done": state["done"],
        "total": state["total"],
        "found": state["found"],
        "filename": state["filename"],
        "headers": state.get("headers") or [],
    }
    if state["status"] == "done":
        view["items"] = state["items"]
    elif state["status"] == "error":
        view["message"] = state["error"]
    return view


def _run_import_preview_task(task_id, filename, data):
    """后台执行预览识别，把进度实时写进任务状态，供轮询接口读取。"""
    from app.lead_import import (MAX_IMPORT_BYTES, extract_file_text, extract_prompt,
                                 parse_import_file_ex, rows_from_llm_json, rows_from_text)
    state = _import_tasks.get(task_id)
    if state is None:
        return
    try:
        if len(data or b"") > MAX_IMPORT_BYTES:
            raise ValueError("文件超过 8MB")
        state["phase"] = "parse"
        state["detail"] = "正在解析表格内容"
        rules = _header_rules_map()
        rows, headers = [], []
        if _is_image_file(filename):
            # 图片：视觉模型 OCR → JSON 行（解析失败退回纯文本提取）
            state["detail"] = "正在识别图片内容（视觉模型）"
            text = _vision_ocr(filename, data)
            llm_rows = rows_from_llm_json(text)
            rows = llm_rows or rows_from_text(text)
        else:
            rows, headers = parse_import_file_ex(filename, data, rules)
            lower = (filename or "").lower()
            if lower.endswith((".docx", ".pdf")):
                state["detail"] = "正在识别文档内容"
                text = extract_file_text(filename, data)
                llm_rows = rows_from_llm_json(_import_llm_text(extract_prompt(text))) if text else []
                if llm_rows:
                    rows = llm_rows
                    headers = []
        if not rows:
            raise ValueError("没有识别到客户信息")
        state["headers"] = headers
        state["total"] = len(rows)
        state["phase"] = "library"
        # 查重走 30 秒缓存，不再每次全库强刷；确认导入时仍会强制核对
        leads = _fetch_leads()
        state["detail"] = "正在比对线索库（%d 家客户）" % len(leads)
        existing = _existing_lead_by_domain(leads)
        state["phase"] = "infer"
        preview = []
        for index, row in enumerate(rows):
            state["done"] = index
            website = str((row or {}).get("website") or "").strip()
            if website:
                state["detail"] = "正在核对客户 %d/%d" % (index + 1, len(rows))
            else:
                state["detail"] = "正在为缺官网客户搜索官网 %d/%d · 已找到 %d 家" % (
                    index + 1, len(rows), state["found"])
            item = _preview_import_row(row, existing)
            if item.get("inferred"):
                state["found"] += 1
            preview.append(item)
        state["done"] = len(rows)
        state["items"] = preview
        state["phase"] = "done"
        state["detail"] = "识别完成"
        state["status"] = "done"
    except Exception as exc:
        print(f"[import] 后台识别失败 {task_id}: {exc}")
        state["phase"] = "error"
        state["error"] = str(exc) or "识别失败"
        state["status"] = "error"


@app.post("/api/leads/import/preview/start")
async def api_import_preview_start(request: Request, file: UploadFile = File(...)):
    """创建后台识别任务并立即返回任务号；进度走 status 轮询。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    if not _can_batch_import(user_info):
        return JSONResponse({"ok": False, "message": "观察者不能导入"}, status_code=403)
    username = str(user_info.get("username") or "").strip()
    filename = file.filename or ""
    data = await file.read()
    with _import_tasks_lock:
        _prune_import_tasks_locked()
        running = [t for t in _import_tasks.values() if t["status"] == "running"]
        for t in running:
            if t["user"] == username:
                return JSONResponse({"ok": False, "message": "上一份文件还在识别中，请等它完成后再上传"}, status_code=400)
        if len(running) >= _IMPORT_TASK_MAX_RUNNING:
            return JSONResponse({"ok": False, "message": "系统正在处理其他识别任务，请稍后再试"}, status_code=429)
        task_id = uuid.uuid4().hex
        _import_tasks[task_id] = {
            "task_id": task_id, "user": username, "filename": filename,
            "status": "running", "phase": "queued", "detail": "正在排队",
            "done": 0, "total": 0, "found": 0, "items": None, "error": "",
            "headers": [], "data": data,
            "ts": time.time(),
        }
    threading.Thread(target=_run_import_preview_task, args=(task_id, filename, data), daemon=True).start()
    return {"ok": True, "task_id": task_id, "filename": filename}


@app.get("/api/leads/import/preview/status")
async def api_import_preview_status(request: Request, task_id: str = ""):
    """轮询识别任务进度。只允许任务创建者查询。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    username = str(user_info.get("username") or "").strip()
    task_id = (task_id or "").strip()
    state = _import_tasks.get(task_id)
    if not state or state["user"] != username:
        return JSONResponse({"ok": False, "message": "任务不存在或已过期"}, status_code=404)
    return _import_task_public(state)


class ImportRemapRequest(BaseModel):
    task_id: str = ""
    header: str = ""
    target: str = ""


@app.post("/api/leads/import/preview/remap")
async def api_import_preview_remap(req: ImportRemapRequest, request: Request):
    """预览时把未识别列头映射到标准字段或自由标签：写规则 + 重跑解析。

    权限：管理员/系统管理员（规则是全局共享的，销售不能改）。
    重跑解析为纯 CPU（秒级），已补搜到的官网直接复用旧结果，不再消耗搜索额度。
    """
    from app.lead_import import parse_import_file_ex
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    role = _role_key(_raw_role(user_info))
    if role not in ("admin", "sysadmin"):
        return JSONResponse({"ok": False, "message": "只有管理员或系统管理员能编辑表头规则"}, status_code=403)
    header = str(req.header or "").strip()
    target = str(req.target or "").strip()
    if not header:
        return JSONResponse({"ok": False, "message": "缺少列头"}, status_code=400)
    if target not in _valid_header_targets():
        return JSONResponse({"ok": False, "message": "目标字段无效"}, status_code=400)
    state = _import_tasks.get(str(req.task_id or "").strip())
    if not state or state["user"] != str(user_info.get("username") or "").strip():
        return JSONResponse({"ok": False, "message": "任务不存在或已过期"}, status_code=404)
    if state.get("status") != "done":
        return JSONResponse({"ok": False, "message": "识别还没完成，稍后再试"}, status_code=400)
    try:
        # 1) 写规则（同词覆盖旧规则）
        tid = _ensure_header_rules_table()
        now_iso = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        rules = _fetch_header_rules(force_refresh=True)
        old = [r for r in rules if r["header"].strip().casefold() == header.casefold()]
        fields = {"表头词": header, "目标字段": target, "备注": "导入预览时映射",
                  "创建人": str(user_info.get("username") or "").strip(), "创建时间": now_iso}
        if old:
            _feishu_api("PUT",
                        f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{old[0]['record_id']}",
                        {"fields": fields})
        else:
            _feishu_api("POST",
                        f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
                        {"fields": fields})
        _invalidate_header_rules_cache()
        # 2) 重跑解析（拿新规则后的 rows/headers）
        rows, headers = parse_import_file_ex(state["filename"], state["data"], _header_rules_map())
        if not rows:
            return JSONResponse({"ok": False, "message": "重跑解析没有识别到客户行"}, status_code=400)
        # 3) 复用旧预览结果：官网/查重状态不重新补搜（省额度省时间），只更新映射后的字段
        old_items = state.get("items") or []
        leads = _fetch_leads()
        existing = _existing_lead_by_domain(leads)
        preview = []
        for index, row in enumerate(rows):
            if index < len(old_items):
                old_item = old_items[index]
                if not str(row.get("website") or "").strip() and old_item.get("website"):
                    row["website"] = old_item["website"]
            preview.append(_preview_import_row(row, existing))
        # 4) 更新任务状态
        state["items"] = preview
        state["headers"] = headers
        state["total"] = len(rows)
        state["done"] = len(rows)
        return _import_task_public(state)
    except Exception as exc:
        print(f"[import] remap 失败: {exc}")
        return JSONResponse({"ok": False, "message": f"重映射失败：{exc}"}, status_code=500)


@app.get("/api/import/header-rules")
async def api_header_rules_list(request: Request):
    """表头规则列表（全员可读——导入预览需要展示；编辑走 POST/DELETE）。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    try:
        rules = _fetch_header_rules()
    except Exception as exc:
        return JSONResponse({"ok": False, "message": f"读取规则失败：{exc}"}, status_code=502)
    try:
        from app.lead_import import builtin_header_aliases
        builtin = builtin_header_aliases()
    except Exception:
        builtin = []
    return {"ok": True, "rules": rules, "targets": _valid_header_targets(), "builtin": builtin}


class HeaderRuleRequest(BaseModel):
    header: str = ""
    target: str = ""
    note: str = ""


@app.post("/api/import/header-rules")
async def api_header_rules_add(req: HeaderRuleRequest, request: Request):
    """添加表头规则（管理员/系统管理员）。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    role = _role_key(_raw_role(user_info))
    if role not in ("admin", "sysadmin"):
        return JSONResponse({"ok": False, "message": "只有管理员或系统管理员能编辑表头规则"}, status_code=403)
    header = str(req.header or "").strip()
    target = str(req.target or "").strip()
    if not header:
        return JSONResponse({"ok": False, "message": "表头词不能为空"}, status_code=400)
    if target not in _valid_header_targets():
        return JSONResponse({"ok": False, "message": "目标字段无效"}, status_code=400)
    try:
        tid = _ensure_header_rules_table()
        rules = _fetch_header_rules(force_refresh=True)
        old = [r for r in rules if r["header"].strip().casefold() == header.casefold()]
        now_iso = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        fields = {"表头词": header, "目标字段": target, "备注": str(req.note or "").strip(),
                  "创建人": str(user_info.get("username") or "").strip(), "创建时间": now_iso}
        if old:
            return JSONResponse({"ok": False, "message": "该表头词已有规则，请先删除旧规则"}, status_code=400)
        _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
                    {"fields": fields})
        _invalidate_header_rules_cache()
        return {"ok": True}
    except Exception as exc:
        return JSONResponse({"ok": False, "message": f"保存规则失败：{exc}"}, status_code=502)


@app.delete("/api/import/header-rules/{record_id}")
async def api_header_rules_delete(record_id: str, request: Request):
    """删除表头规则（管理员/系统管理员）。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    role = _role_key(_raw_role(user_info))
    if role not in ("admin", "sysadmin"):
        return JSONResponse({"ok": False, "message": "只有管理员或系统管理员能编辑表头规则"}, status_code=403)
    try:
        tid = _ensure_header_rules_table()
        _feishu_api("DELETE",
                    f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}")
        _invalidate_header_rules_cache()
        return {"ok": True}
    except Exception as exc:
        return JSONResponse({"ok": False, "message": f"删除规则失败：{exc}"}, status_code=502)


@app.post("/api/leads/import/preview")
async def api_leads_import_preview(request: Request, file: UploadFile = File(...)):
    """上传文件后识别客户行，只返回预览，不写线索库。"""
    from app.lead_import import extract_file_text, extract_prompt, parse_import_file, rows_from_llm_json
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    if not _can_batch_import(user_info):
        return JSONResponse({"ok": False, "message": "观察者不能导入"}, status_code=403)
    filename = file.filename or ""
    data = await file.read()
    try:
        rows = parse_import_file(filename, data)
        lower = filename.lower()
        if lower.endswith((".docx", ".pdf")):
            text = extract_file_text(filename, data)
            llm_rows = rows_from_llm_json(_import_llm_text(extract_prompt(text))) if text else []
            if llm_rows:
                rows = llm_rows
    except ValueError as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)
    except Exception as exc:
        print(f"[import] 识别失败: {exc}")
        return JSONResponse({"ok": False, "message": f"识别失败：{exc}"}, status_code=400)
    if not rows:
        return JSONResponse({"ok": False, "message": "没有识别到客户信息"}, status_code=400)
    try:
        existing = _existing_lead_by_domain(_fetch_leads(force_refresh=True))
    except Exception as exc:
        return JSONResponse({"ok": False, "message": f"读取线索库失败：{exc}"}, status_code=502)
    preview = [_preview_import_row(row, existing) for row in rows]
    return {"ok": True, "items": preview, "filename": filename}


@app.post("/api/leads/import/confirm")
async def api_leads_import_confirm(req: ImportConfirmRequest, request: Request):
    """确认后才写入。待补官网和重复官网跳过。写入后按现有流程判型。"""
    from app.lead_import import IMPORT_SOURCE, normalize_row, normalize_website
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    if not _can_batch_import(user_info):
        return JSONResponse({"ok": False, "message": "观察者不能导入"}, status_code=403)
    username = str(user_info.get("username") or "").strip()
    hold = _import_hold_for(user_info)
    if _raw_role(user_info) == "sales" and not hold:
        return JSONResponse({"ok": False, "message": "缺少导入人信息"}, status_code=400)
    try:
        existing_leads = _fetch_leads(force_refresh=True)
    except Exception as exc:
        return JSONResponse({"ok": False, "message": f"读取线索库失败：{exc}"}, status_code=502)
    existing = _existing_lead_by_domain(existing_leads)
    tid = _ensure_leads_table()
    now_iso = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    written = []
    skipped = []
    seen_domains = set()
    for raw in req.rows or []:
        row = normalize_row(raw)
        raw_website = str(row.get("website") or "").strip()
        # 一格多个官网（分号/换行分隔）：拆开取第一个入库，其余存跟进备注不丢数据
        site_list = [u.strip() for u in re.split(r"[;\n]+", raw_website) if u.strip()]
        extra_sites = site_list[1:] if len(site_list) > 1 else []
        website = normalize_website(site_list[0] if site_list else "")
        if extra_sites:
            row["website"] = website
        if not website or not _real_website(website) or _import_host_blocked(website):
            skipped.append({"company": row.get("company"), "reason": "待补官网"})
            continue
        domain = _registrable_domain(website)
        if domain and (domain in existing or domain in seen_domains):
            current = existing.get(domain) or {}
            skipped.append({
                "company": row.get("company"),
                "reason": "重复",
                "claimer": str(current.get("认领人") or "").strip(),
            })
            continue
        if domain:
            seen_domains.add(domain)
        remark_extra = ""
        if extra_sites:
            remark_extra = "其他官网：" + "；".join(normalize_website(s) for s in extra_sites)
        custom_tags = row.get("custom_tags") if isinstance(row.get("custom_tags"), dict) else {}
        tags_text = "；".join(f"{k}：{v}" for k, v in custom_tags.items())
        fields = {
            "线索标题": "%s（%s）" % (row.get("company") or website, row.get("region") or ""),
            "商机类型": "渠道动态",
            "公司/机构": row.get("company") or "",
            "摘要": "",
            "来源": IMPORT_SOURCE,
            "搜索来源": website,
            "地区": row.get("region") or "未知",
            "发布日期": now_iso[:10],
            "认领状态": "未认领",
            "认领人": "",
            "认领时间": "",
            "状态": "跟进中",
            "联系邮箱": row.get("email") or "",
            "跟进备注": remark_extra,
            "邮箱来源": "文件导入" if row.get("email") else "",
            "补搜状态": "未补搜",
            "官网": website,
            "行业": "",
            "邮箱格式": "",
            "决策人": row.get("decision_maker") or "",
            "LinkedIn": row.get("linkedin") or "",
            "进口记录": "",
            "入池时间": now_iso,
            "电话": row.get("phone") or "",
            "导入人": username,
            "导入归属": hold,
            "自定义标签": tags_text,
        }
        try:
            resp = _feishu_api(
                "POST",
                f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
                {"fields": fields})
            record_id = resp.get("data", {}).get("record", {}).get("record_id", "")
        except Exception as exc:
            print(f"[import] 写入失败: {exc}")
            skipped.append({"company": row.get("company"), "reason": "写入失败"})
            continue
        if not record_id:
            skipped.append({"company": row.get("company"), "reason": "写入失败"})
            continue
        written.append({
            "record_id": record_id,
            "官网": website,
            "搜索来源": website,
            "联系邮箱": row.get("email") or "",
            "公司/机构": row.get("company") or "",
            "来源": IMPORT_SOURCE,
            "地区": row.get("region") or "",
        })
        if domain:
            existing[domain] = {"认领人": "", "官网": website}
    _invalidate_leads_cache()
    by_market = {}
    for item in written:
        by_market.setdefault(_judge_market_for_region(item.get("地区")), []).append(item)
    for market_code, records in by_market.items():
        _start_judge_background(records, market_code=market_code)
    return {
        "ok": True,
        "written": len(written),
        "skipped": skipped,
        "message": "已写入 %s 条，开始判型" % len(written),
    }


@app.get("/api/leads/assign-sales")
async def api_leads_assign_sales(request: Request):
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    if not _can_assign_claimer(user_info):
        return JSONResponse({"ok": False, "message": "仅管理员可分配认领人"}, status_code=403)
    items = []
    for row in _account_rows(_get_users()):
        if str(row.get("role") or "").strip().lower() != "sales":
            continue
        if row.get("enabled", True) is False:
            continue
        items.append({
            "username": row.get("username") or "",
            "name": row.get("name") or row.get("username") or "",
        })
    return {"ok": True, "items": items}


@app.post("/api/leads/{record_id}/assign")
async def api_leads_assign_claimer(record_id: str, req: AssignClaimerRequest, request: Request):
    """管理员把未认领或已认领客户分给一位启用中的销售。跟进备注、联系方式和发信记录保留。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    if not _can_assign_claimer(user_info):
        return JSONResponse({"ok": False, "message": "仅管理员可分配认领人"}, status_code=403)
    target = str(req.username or "").strip()
    sales = None
    for row in _account_rows(_get_users()):
        if str(row.get("username") or "") == target:
            sales = row
            break
    if not sales or str(sales.get("role") or "").strip().lower() != "sales" or sales.get("enabled", True) is False:
        return JSONResponse({"ok": False, "message": "只能分配给启用中的销售"}, status_code=400)
    claimer = str(sales.get("name") or "").strip() or target
    fields = _load_lead_fields(record_id)
    if fields is None:
        return JSONResponse({"ok": False, "message": "线索不存在"}, status_code=404)
    now_iso = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
    ok = _update_leads_record(record_id, {
        "认领状态": "已认领",
        "认领人": claimer,
        "认领时间": now_iso,
    })
    if not ok:
        return JSONResponse({"ok": False, "message": "分配失败"}, status_code=502)
    _record_operation(user_info, "分配认领人", record_id, claimer)
    _start_claim_enrich(record_id)
    return {"ok": True, "claimer": claimer, "claim_time": now_iso}


@app.post("/api/leads/{record_id}/unassign")
async def api_leads_revoke_claimer(record_id: str, request: Request):
    """撤销分配：收回客户归属，回到公海未认领状态。跟进数据保留。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    if not _can_assign_claimer(user_info):
        return JSONResponse({"ok": False, "message": "仅管理员可收回归属"}, status_code=403)
    fields = _load_lead_fields(record_id)
    if fields is None:
        return JSONResponse({"ok": False, "message": "线索不存在"}, status_code=404)
    claimer = str(fields.get("认领人") or "").strip()
    if not claimer:
        return JSONResponse({"ok": False, "message": "该线索当前没有认领人"}, status_code=400)
    ok = _update_leads_record(record_id, {
        "认领状态": "未认领",
        "认领人": "",
        "认领时间": "",
    })
    if not ok:
        return JSONResponse({"ok": False, "message": "收回失败"}, status_code=502)
    _invalidate_leads_cache()
    _record_operation(user_info, "撤销分配收回归属", record_id, claimer)
    return {"ok": True, "claimer": "", "message": "已收回「%s」的客户归属，线索回到公海未认领状态" % claimer}


@app.get("/api/leads/public")
async def api_leads_public(request: Request, verdict_filter: str = "all"):
    """信号库。系统管理员和管理员看各市场待认领客户，其他人只看自己的负责市场。"""
    from app.account_market import codes_in_stored, public_lead_view
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    try:
        accounts = _account_rows(_get_users())
        username = str(user_info.get("username") or "").strip()
        role = canonical_role(user_info.get("role"))
        mine = next((row for row in accounts if str(row.get("username") or "") == username), {})
        all_leads = _apply_follow_decay(_fetch_leads())
        leads = _filter_public_leads(all_leads, verdict_filter, accounts, username, role)
        return {
            "ok": True,
            "items": [public_lead_view(ld, accounts, username, role) for ld in leads],
            "stats": {"total": len(leads)},
            "has_market": (
                role in ("sysadmin", "admin")
                or bool(codes_in_stored(mine.get("market")))
                or any(str(ld.get("来源") or "").strip() == "文件导入" for ld in leads)
            ),
        }
    except Exception as e:
        print(f"[leads] 公海池读取失败: {e}")
        return JSONResponse({"ok": False, "message": f"读取公海池失败：{e}"}, status_code=502)


@app.get("/api/leads/my")
async def api_leads_my(request: Request):
    """私海池：只返回当前登录用户姓名认领的线索，按认领时间降序。
    忽略 X-Sales-Id，避免用请求头读取他人私海。需JWT认证。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)

    def _norm_name(s):
        return "".join(str(s or "").split()).casefold()

    identity = _auth_display_name(user_info)
    norm_identity = _norm_name(identity)
    if not norm_identity:
        return {"ok": True, "items": [], "stats": {"total": 0}}
    try:
        leads = _apply_follow_decay(_fetch_leads())
        my_leads = [l for l in leads
                    if l.get("认领状态") == "已认领"
                    and _norm_name(l.get("认领人")) == norm_identity]
        my_leads.sort(key=lambda x: x.get("认领时间", ""), reverse=True)
        return {"ok": True, "items": my_leads, "stats": {"total": len(my_leads)}}
    except Exception as e:
        print(f"[leads] 私海池读取失败: {e}")
        return JSONResponse({"ok": False, "message": f"读取私海池失败：{e}"}, status_code=502)


class LeadFeedbackRequest(BaseModel):
    result: str = ""
    reason: str = ""


class LeadReviewRequest(BaseModel):
    action: str = ""
    country: str = ""
    reason: str = ""


def _reviewer_or_403(user_info):
    """反馈审核：系统管理员与管理员。销售 403。"""
    return _require_role(user_info, MANAGER_ROLES, "仅管理员可审核反馈")


@app.post("/api/leads/{record_id}/feedback")
async def api_lead_feedback(record_id: str, req: LeadFeedbackRequest, request: Request):
    """信号卡快捷反馈。已有反馈结果则拒绝重复提交。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    result = (req.result or "").strip()
    if result == "有效":
        return JSONResponse({"ok": False, "message": "有效请通过认领提交"}, status_code=400)
    if result not in ("无效", "存疑"):
        return JSONResponse({"ok": False, "message": "反馈结果无效"}, status_code=400)
    fields = _load_lead_fields(record_id)
    if fields is None:
        return JSONResponse({"ok": False, "message": "线索不存在"}, status_code=404)
    if str(_tv(fields.get("反馈结果")) or "").strip():
        return JSONResponse({"ok": False, "message": "该线索已反馈"}, status_code=409)
    if str(_tv(fields.get("认领状态")) or "").strip() == "已认领":
        return JSONResponse({"ok": False, "message": "已认领线索不再反馈"}, status_code=409)
    try:
        denied = _signal_library_denial(user_info, fields)
    except Exception as e:
        print(f"[leads] 读取负责市场失败: {e}")
        return JSONResponse({"ok": False, "message": f"读取负责市场失败：{e}"}, status_code=502)
    if denied:
        return denied
    now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    sales = _auth_display_name(user_info)
    ok = _update_leads_record(record_id, {
        "反馈结果": result,
        "反馈原因": "",
        "反馈时间": now,
        "反馈销售": sales,
        "审核状态": "",
        "审核动作": "",
        "审核人": "",
        "审核时间": "",
        "驳回原因": "",
    })
    if not ok:
        return JSONResponse({"ok": False, "message": "反馈保存失败"}, status_code=502)
    _record_operation(user_info, result, record_id, "")
    return {"ok": True, "result": result, "reason": "", "time": now}


def _pending_feedback_rows(leads):
    """队列只收未审核的无效/存疑。有效已落在线索记录上，不进待审。"""
    items = []
    for ld in leads:
        result = str(ld.get("反馈结果") or "").strip()
        if result not in ("无效", "存疑"):
            continue
        if str(ld.get("审核状态") or "").strip():
            continue
        items.append(ld)
        items.sort(key=lambda x: x.get("反馈时间") or "", reverse=True)
    return items


@app.get("/api/leads/feedback-queue")
async def api_feedback_queue(request: Request):
    """未审核的无效/存疑。有效不进队列。管理员可见。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reviewer_or_403(user_info)
    if blocked:
        return blocked
    started = time.perf_counter()
    source = "scan"
    try:
        # 与 _fetch_leads 同源（环境变量指定的线索表）。60 秒内复用全表缓存。
        leads, from_cache = _cached_table_leads(_ensure_leads_table())
        if from_cache:
            source = "cache"
        items = _pending_feedback_rows(leads)
    except Exception as e:
        return JSONResponse({"ok": False, "message": f"读取审核队列失败：{e}"}, status_code=502)
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    return {"ok": True, "items": items, "total": len(items), "elapsed_ms": elapsed_ms, "source": source}


INVALID_POOL_TABLE = "无效沉淀池"
MACHINE_POOL_TABLE = "系统排除池"
INVALID_POOL_FIELDS = [
    {"field_name": "来源", "type": 1},
    {"field_name": "搜索来源", "type": 1},
    {"field_name": "域名", "type": 1},
    {"field_name": "判型", "type": 1},
    {"field_name": "地区", "type": 1},
    {"field_name": "地区置信", "type": 1},
    {"field_name": "反馈销售", "type": 1},
    {"field_name": "驳回原因", "type": 1},
    {"field_name": "反馈时间", "type": 1},
    {"field_name": "入池时间", "type": 1},
]
MACHINE_POOL_FIELDS = [
    {"field_name": "来源", "type": 1},
    {"field_name": "排除原因", "type": 1},
    {"field_name": "搜索来源", "type": 1},
    {"field_name": "域名", "type": 1},
    {"field_name": "判型", "type": 1},
    {"field_name": "地区", "type": 1},
    {"field_name": "入池时间", "type": 1},
]
REVIEW_COUNTRY_COMMON = (
    ("Turkey", "土耳其"), ("UK", "英国"), ("Germany", "德国"), ("France", "法国"),
    ("Italy", "意大利"), ("Spain", "西班牙"), ("Netherlands", "荷兰"), ("Poland", "波兰"),
    ("Czech Republic", "捷克"), ("Denmark", "丹麦"), ("Sweden", "瑞典"), ("Norway", "挪威"),
    ("Finland", "芬兰"), ("Russia", "俄罗斯"), ("Egypt", "埃及"),
    ("Saudi Arabia", "沙特"), ("United Arab Emirates", "阿联酋"), ("Israel", "以色列"),
    ("South Africa", "南非"), ("Kenya", "肯尼亚"), ("Tanzania", "坦桑尼亚"),
    ("Nigeria", "尼日利亚"), ("India", "印度"), ("Indonesia", "印尼"),
    ("Malaysia", "马来西亚"), ("Thailand", "泰国"), ("Vietnam", "越南"),
    ("Philippines", "菲律宾"), ("Japan", "日本"), ("South Korea", "韩国"),
    ("Canada", "加拿大"), ("United States", "美国"), ("Mexico", "墨西哥"),
    ("Brazil", "巴西"), ("Argentina", "阿根廷"), ("Chile", "智利"),
    ("Colombia", "哥伦比亚"), ("Australia", "澳大利亚"), ("New Zealand", "新西兰"),
    ("Belgium", "比利时"), ("China", "中国"),
)
REVIEW_COUNTRY_REST = (
    ("Afghanistan", "阿富汗"), ("Albania", "阿尔巴尼亚"), ("Algeria", "阿尔及利亚"),
    ("Andorra", "安道尔"), ("Angola", "安哥拉"), ("Antigua and Barbuda", "安提瓜和巴布达"),
    ("Armenia", "亚美尼亚"), ("Austria", "奥地利"), ("Azerbaijan", "阿塞拜疆"),
    ("Bahamas", "巴哈马"), ("Bahrain", "巴林"), ("Bangladesh", "孟加拉国"),
    ("Barbados", "巴巴多斯"), ("Belarus", "白俄罗斯"), ("Belize", "伯利兹"),
    ("Benin", "贝宁"), ("Bhutan", "不丹"), ("Bolivia", "玻利维亚"),
    ("Bosnia and Herzegovina", "波黑"), ("Botswana", "博茨瓦纳"),
    ("Brunei Darussalam", "文莱"), ("Bulgaria", "保加利亚"), ("Burkina Faso", "布基纳法索"),
    ("Burundi", "布隆迪"), ("Cabo Verde", "佛得角"), ("Cambodia", "柬埔寨"),
    ("Cameroon", "喀麦隆"), ("Central African Republic", "中非"), ("Chad", "乍得"),
    ("Comoros", "科摩罗"), ("Congo", "刚果（布）"), ("Costa Rica", "哥斯达黎加"),
    ("Cote d'Ivoire", "科特迪瓦"), ("Croatia", "克罗地亚"), ("Cuba", "古巴"),
    ("Cyprus", "塞浦路斯"), ("Democratic Republic of the Congo", "刚果（金）"),
    ("Djibouti", "吉布提"), ("Dominica", "多米尼克"), ("Dominican Republic", "多米尼加"),
    ("Ecuador", "厄瓜多尔"), ("El Salvador", "萨尔瓦多尔"), ("Equatorial Guinea", "赤道几内亚"),
    ("Eritrea", "厄立特里亚"), ("Estonia", "爱沙尼亚"), ("Eswatini", "斯威士兰"),
    ("Ethiopia", "埃塞俄比亚"), ("Fiji", "斐济"), ("Gabon", "加蓬"),
    ("Gambia", "冈比亚"), ("Georgia", "格鲁吉亚"), ("Ghana", "加纳"),
    ("Greece", "希腊"), ("Grenada", "格林纳达"), ("Guatemala", "危地马拉"),
    ("Guinea", "几内亚"), ("Guinea-Bissau", "几内亚比绍"), ("Guyana", "圭亚那"),
    ("Haiti", "海地"), ("Honduras", "洪都拉斯"), ("Hungary", "匈牙利"),
    ("Iceland", "冰岛"), ("Iran", "伊朗"), ("Iraq", "伊拉克"),
    ("Ireland", "爱尔兰"), ("Jamaica", "牙买加"), ("Jordan", "约旦"),
    ("Kazakhstan", "哈萨克斯坦"), ("Kiribati", "基里巴斯"), ("Kuwait", "科威特"),
    ("Kyrgyzstan", "吉尔吉斯斯坦"), ("Laos", "老挝"), ("Latvia", "拉脱维亚"),
    ("Lebanon", "黎巴嫩"), ("Lesotho", "莱索托"), ("Liberia", "利比里亚"),
    ("Libya", "利比亚"), ("Liechtenstein", "列支敦士登"), ("Lithuania", "立陶宛"),
    ("Luxembourg", "卢森堡"), ("Madagascar", "马达加斯加"), ("Malawi", "马拉维"),
    ("Maldives", "马尔代夫"), ("Mali", "马里"), ("Malta", "马耳他"),
    ("Marshall Islands", "马绍尔群岛"), ("Mauritania", "毛里塔尼亚"), ("Mauritius", "毛里求斯"),
    ("Micronesia", "密克罗尼西亚"), ("Moldova", "摩尔多瓦"), ("Monaco", "摩纳哥"),
    ("Mongolia", "蒙古"), ("Montenegro", "黑山"), ("Morocco", "摩洛哥"),
    ("Mozambique", "莫桑比克"), ("Myanmar", "缅甸"), ("Namibia", "纳米比亚"),
    ("Nauru", "瑙鲁"), ("Nepal", "尼泊尔"), ("Nicaragua", "尼加拉瓜"),
    ("Niger", "尼日尔"), ("North Korea", "朝鲜"), ("North Macedonia", "北马其顿"),
    ("Oman", "阿曼"), ("Pakistan", "巴基斯坦"), ("Palau", "帕劳"),
    ("Panama", "巴拿马"), ("Papua New Guinea", "巴布亚新几内亚"), ("Paraguay", "巴拉圭"),
    ("Peru", "秘鲁"), ("Portugal", "葡萄牙"), ("Qatar", "卡塔尔"),
    ("Romania", "罗马尼亚"), ("Rwanda", "卢旺达"),
    ("Saint Kitts and Nevis", "圣基茨和尼维斯"), ("Saint Lucia", "圣卢西亚"),
    ("Saint Vincent and the Grenadines", "圣文森特和格林纳丁斯"),
    ("Samoa", "萨摩亚"), ("San Marino", "圣马力诺"),
    ("Sao Tome and Principe", "圣多美和普林西比"), ("Senegal", "塞内加尔"),
    ("Serbia", "塞尔维亚"), ("Seychelles", "塞舌尔"), ("Sierra Leone", "塞拉利昂"),
    ("Singapore", "新加坡"), ("Slovakia", "斯洛伐克"), ("Slovenia", "斯洛文尼亚"),
    ("Solomon Islands", "所罗门群岛"), ("Somalia", "索马里"), ("South Sudan", "南苏丹"),
    ("Sri Lanka", "斯里兰卡"), ("Sudan", "苏丹"), ("Suriname", "苏里南"),
    ("Switzerland", "瑞士"), ("Syria", "叙利亚"), ("Tajikistan", "塔吉克斯坦"),
    ("Timor-Leste", "东帝汶"), ("Togo", "多哥"), ("Tonga", "汤加"),
    ("Trinidad and Tobago", "特立尼达和多巴哥"), ("Tunisia", "突尼斯"),
    ("Turkmenistan", "土库曼斯坦"), ("Tuvalu", "图瓦卢"), ("Uganda", "乌干达"),
    ("Ukraine", "乌克兰"), ("Uruguay", "乌拉圭"), ("Uzbekistan", "乌兹别克斯坦"),
    ("Vanuatu", "瓦努阿图"), ("Venezuela", "委内瑞拉"), ("Yemen", "也门"),
    ("Zambia", "赞比亚"), ("Zimbabwe", "津巴布韦"),
)
REVIEW_COUNTRY_OPTIONS = REVIEW_COUNTRY_COMMON + tuple(
    sorted(REVIEW_COUNTRY_REST, key=lambda row: row[0].lower())
)
_named_table_ids = {}


def _review_countries():
    common = {en for en, _zh in REVIEW_COUNTRY_COMMON}
    return [
        {"value": en, "label": zh, "group": "common" if en in common else "all"}
        for en, zh in REVIEW_COUNTRY_OPTIONS
    ]


def _review_country_value(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    for en, zh in REVIEW_COUNTRY_OPTIONS:
        if text == en or text == zh:
            return en
    return ""


def _ensure_named_table(name: str, schema: list) -> str:
    cached = _named_table_ids.get(name)
    if cached:
        return cached
    resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables?page_size=100")
    tid = ""
    for table in resp.get("data", {}).get("items", []):
        if table.get("name") == name:
            tid = table.get("table_id") or ""
            break
    if not tid:
        created = _feishu_api(
            "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables",
            {"table": {"name": name, "default_view_name": "列表", "fields": schema}})
        tid = (created.get("data") or {}).get("table_id") or ""
        if created.get("code") not in (0, None) or not tid:
            raise RuntimeError(created.get("msg") or f"创建{name}失败")
    else:
        _ensure_table_text_fields(tid, schema)
    _named_table_ids[name] = tid
    return tid


def _ensure_table_text_fields(tid: str, schema: list):
    resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields?page_size=100")
    existing = {item.get("field_name", "") for item in resp.get("data", {}).get("items", [])}
    for fdef in schema:
        if fdef["field_name"] in existing:
            continue
        _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/fields", fdef)


def _append_named_record(name: str, schema: list, fields: dict) -> str:
    tid = _ensure_named_table(name, schema)
    resp = _feishu_api(
        "POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records",
        {"fields": fields})
    rec = ((resp.get("data") or {}).get("record") or {}).get("record_id") or ""
    if resp.get("code") not in (0, None) or not rec:
        raise RuntimeError(resp.get("msg") or f"写入{name}失败")
    return rec


def _record_operation(user_info, action, target="", summary=""):
    """成功之后补一条操作日志。写失败只打印，不改变原来的结果。"""
    from app.operation_log import LOG_FIELDS, LOG_TABLE, build_operation_record
    try:
        _append_named_record(
            LOG_TABLE, LOG_FIELDS,
            build_operation_record(user_info, action, target, summary))
    except Exception as exc:
        print(f"[oplog] 写入操作日志失败: {exc}")


def _load_operation_logs():
    from app.operation_log import LOG_COLUMNS, LOG_FIELDS, LOG_TABLE, sort_operation_logs
    tid = _ensure_named_table(LOG_TABLE, LOG_FIELDS)
    rows = []
    page_token = None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=500"
        if page_token:
            path += f"&page_token={page_token}"
        resp = _feishu_api("GET", path, timeout=20)
        data = resp.get("data") or {}
        for item in data.get("items") or []:
            fields = item.get("fields") or {}
            rows.append({key: _tv(fields.get(key)) for key in LOG_COLUMNS})
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
        if not page_token:
            break
    return sort_operation_logs(rows)


@app.get("/api/admin/operation-logs")
async def api_operation_logs(request: Request):
    """操作日志。仅系统管理员按时间倒序查看，最多 200 条。管理员和业务员 403。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    denied = _require_role(user_info, ("sysadmin",), "仅系统管理员可查看操作日志")
    if denied:
        return denied
    try:
        items = _load_operation_logs()
    except Exception as exc:
        print(f"[oplog] 读取操作日志失败: {exc}")
        return JSONResponse({"ok": False, "message": f"读取操作日志失败：{exc}"}, status_code=502)
    return {"ok": True, "items": items, "total": len(items)}


def _knowledge_actor(request: Request):
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info or not str(user_info.get("username") or "").strip():
        return None, JSONResponse({"ok": False, "message": "未登录"}, status_code=401)
    return user_info, None


def _knowledge_error(exc):
    from app.knowledge_submissions import KnowledgeError
    if isinstance(exc, KnowledgeError):
        return JSONResponse({"ok": False, "message": exc.message}, status_code=exc.status)
    return None


def _load_knowledge_rows():
    from app.knowledge_submissions import ATTACHMENT_FIELD, TABLE_NAME, TEXT_COLUMNS, field_schema
    tid = _ensure_named_table(TABLE_NAME, field_schema())
    rows = []
    page_token = None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=500"
        if page_token:
            path += f"&page_token={page_token}"
        resp = _feishu_api("GET", path, timeout=20)
        data = resp.get("data") or {}
        for item in data.get("items") or []:
            fields = item.get("fields") or {}
            row = {"record_id": item.get("record_id") or ""}
            for key in TEXT_COLUMNS:
                row[key] = _tv(fields.get(key)).strip()
            row[ATTACHMENT_FIELD] = fields.get(ATTACHMENT_FIELD) or []
            rows.append(row)
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
        if not page_token:
            break
    return rows


def _update_knowledge_record(record_id: str, fields: dict):
    from app.knowledge_submissions import TABLE_NAME, field_schema
    tid = _ensure_named_table(TABLE_NAME, field_schema())
    resp = _feishu_api(
        "PUT",
        f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
        {"fields": fields},
    )
    if resp.get("code") not in (0, None):
        raise RuntimeError(resp.get("msg") or "知识提交更新失败")


def _knowledge_upload_body(boundary, filename, content, app_token):
    line = b"\r\n"
    safe_name = str(filename or "file").replace('"', "").replace("\r", "").replace("\n", "")
    extra = json.dumps({"drive_route_token": app_token}, ensure_ascii=False)
    fields = (
        ("file_name", safe_name),
        ("parent_type", "bitable_file"),
        ("parent_node", app_token),
        ("size", str(len(content))),
        ("extra", extra),
    )
    chunks = []
    for name, value in fields:
        chunks.append(b"--" + boundary.encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"'.encode())
        chunks.append(b"")
        chunks.append(str(value).encode())
    chunks.append(b"--" + boundary.encode())
    chunks.append(
        f'Content-Disposition: form-data; name="file"; filename="{safe_name}"'.encode()
    )
    chunks.append(b"Content-Type: application/octet-stream")
    chunks.append(b"")
    chunks.append(content)
    chunks.append(b"--" + boundary.encode() + b"--")
    return line.join(chunks)


def _upload_bitable_media(filename, content: bytes) -> str:
    """把附件传到当前多维表格应用，返回 file_token。失败则抛错，不写记录。"""
    import urllib.error as _ue
    import urllib.request as _ur
    import uuid
    boundary = uuid.uuid4().hex
    body = _knowledge_upload_body(boundary, filename, content, FEISHU_ATK)
    request = _ur.Request(
        "https://open.feishu.cn/open-apis/drive/v1/medias/upload_all",
        data=body,
        headers={
            "Authorization": f"Bearer {_feishu_token()}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    try:
        with _ur.urlopen(request, timeout=60) as response:
            data = json.loads(response.read())
    except _ue.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode()[:300]
        except Exception:
            pass
        raise RuntimeError(detail or "附件上传失败")
    if data.get("code") not in (0, None):
        raise RuntimeError(data.get("msg") or "附件上传失败")
    file_token = str((data.get("data") or {}).get("file_token") or "").strip()
    if not file_token:
        raise RuntimeError("附件上传失败")
    return file_token


@app.post("/api/knowledge/submissions")
async def api_knowledge_submit(request: Request):
    """登录用户提交知识资料。附件上传失败则整次失败，不写记录。"""
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import TABLE_NAME, KnowledgeError, field_schema, prepare_feedback
    form = await request.form()
    payload = {
        "关联产品": form.get("关联产品") or form.get("product") or "",
        "标题": form.get("标题") or form.get("title") or "",
        "说明": form.get("说明") or form.get("detail") or "",
        "链接": form.get("链接") or form.get("link") or "",
    }
    filename, content = await _knowledge_form_file(form)
    try:
        prepared = prepare_feedback(
            user_info, payload, filename=filename, size=len(content))
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    fields = dict(prepared["fields"])
    if prepared["needs_upload"]:
        try:
            file_token = _upload_bitable_media(filename, content)
        except Exception as exc:
            print(f"[knowledge] 附件上传失败: {exc}")
            return JSONResponse({"ok": False, "message": "附件上传失败"}, status_code=502)
        fields["附件"] = [{"file_token": file_token}]
    try:
        record_id = _append_named_record(TABLE_NAME, field_schema(), fields)
    except Exception as exc:
        print(f"[knowledge] 提交写入失败: {exc}")
        return JSONResponse({"ok": False, "message": f"提交失败：{exc}"}, status_code=502)
    return {"ok": True, "record_id": record_id}


@app.get("/api/knowledge/submissions")
async def api_knowledge_submissions(request: Request, status: str = ""):
    """普通用户只看自己的提交。系统管理员可看全部，并可按状态筛选。"""
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import KnowledgeError, visible_submissions
    try:
        rows = visible_submissions(_load_knowledge_rows(), user_info, status)
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    except Exception as exc:
        print(f"[knowledge] 读取提交失败: {exc}")
        return JSONResponse({"ok": False, "message": f"读取提交失败：{exc}"}, status_code=502)
    return {"ok": True, "items": rows}


@app.get("/api/knowledge/published")
async def api_knowledge_published(request: Request):
    """已通过的知识提交，供产品知识和品牌资产展示。"""
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import published_submissions
    try:
        rows = published_submissions(_load_knowledge_rows())
    except Exception as exc:
        print(f"[knowledge] 读取已通过资料失败: {exc}")
        return JSONResponse({"ok": False, "message": f"读取已通过资料失败：{exc}"}, status_code=502)
    return {"ok": True, "items": rows}


@app.post("/api/knowledge/submissions/{record_id}/review")
async def api_knowledge_review(record_id: str, request: Request):
    """系统管理员审核。不写产品表。日志失败只打印。"""
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import KnowledgeError, prepare_review
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    try:
        current = next(
            (row for row in _load_knowledge_rows() if row.get("record_id") == record_id),
            None,
        )
    except Exception as exc:
        print(f"[knowledge] 读取待审资料失败: {exc}")
        return JSONResponse({"ok": False, "message": f"读取待审资料失败：{exc}"}, status_code=502)
    if not current:
        return JSONResponse({"ok": False, "message": "记录不存在"}, status_code=404)
    try:
        decision = prepare_review(
            user_info,
            current,
            body.get("action") or body.get("动作") or "",
            body.get("reason") if body.get("reason") is not None else body.get("退回原因"),
        )
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    try:
        _update_knowledge_record(record_id, decision["fields"])
    except Exception as exc:
        print(f"[knowledge] 审核写入失败: {exc}")
        return JSONResponse({"ok": False, "message": f"审核失败：{exc}"}, status_code=502)
    _record_operation(
        user_info,
        decision["log_action"],
        decision["log_target"],
        decision["log_summary"],
    )
    return {"ok": True}


async def _knowledge_own_feedback(record_id: str, request: Request, prepare):
    user_info, err = _knowledge_actor(request)
    if err:
        return None, None, err
    from app.knowledge_submissions import KnowledgeError
    try:
        current = next(
            (row for row in _load_knowledge_rows() if row.get("record_id") == record_id),
            None,
        )
    except Exception as exc:
        print(f"[knowledge] 读取反馈失败: {exc}")
        return None, None, JSONResponse({"ok": False, "message": f"读取失败：{exc}"}, status_code=502)
    if not current:
        return None, None, JSONResponse({"ok": False, "message": "记录不存在"}, status_code=404)
    try:
        prepared = prepare(user_info, current)
    except KnowledgeError as exc:
        return None, None, _knowledge_error(exc)
    return current, prepared, None


@app.post("/api/knowledge/submissions/{record_id}/withdraw")
async def api_knowledge_withdraw(record_id: str, request: Request):
    """提交人撤回自己的待审核产品反馈。由服务端删除知识提交记录。"""
    from app.knowledge_submissions import prepare_withdraw
    _current, _prepared, err = await _knowledge_own_feedback(record_id, request, prepare_withdraw)
    if err:
        return err
    try:
        _delete_knowledge_record(record_id)
    except Exception as exc:
        print(f"[knowledge] 撤回失败: {exc}")
        return JSONResponse({"ok": False, "message": f"撤回失败：{exc}"}, status_code=502)
    return {"ok": True}


@app.put("/api/knowledge/submissions/{record_id}")
async def api_knowledge_feedback_edit(record_id: str, request: Request):
    """提交人编辑自己的待审核产品反馈。上传失败则不改原记录。"""
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import KnowledgeError, prepare_feedback_edit
    form = await request.form()
    payload = {
        "说明": form.get("说明") or form.get("detail") or "",
        "链接": form.get("链接") or form.get("link") or "",
        "关联产品": form.get("关联产品") or form.get("product") or "",
    }
    filename, content = await _knowledge_form_file(form)
    try:
        current = next(
            (row for row in _load_knowledge_rows() if row.get("record_id") == record_id),
            None,
        )
    except Exception as exc:
        print(f"[knowledge] 读取反馈失败: {exc}")
        return JSONResponse({"ok": False, "message": f"读取失败：{exc}"}, status_code=502)
    if not current:
        return JSONResponse({"ok": False, "message": "记录不存在"}, status_code=404)
    try:
        prepared = prepare_feedback_edit(
            user_info, current, payload, filename=filename, size=len(content))
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    fields = dict(prepared["fields"])
    if prepared["needs_upload"]:
        try:
            file_token = _upload_bitable_media(filename, content)
        except Exception as exc:
            print(f"[knowledge] 反馈附件上传失败: {exc}")
            return JSONResponse({"ok": False, "message": "附件上传失败"}, status_code=502)
        fields["附件"] = [{"file_token": file_token}]
    try:
        _update_knowledge_record(record_id, fields)
    except Exception as exc:
        print(f"[knowledge] 编辑反馈失败: {exc}")
        return JSONResponse({"ok": False, "message": f"保存失败：{exc}"}, status_code=502)
    return {"ok": True}


async def _knowledge_form_file(form):
    upload = form.get("file") or form.get("附件")
    filename = ""
    content = b""
    if upload is not None and hasattr(upload, "read"):
        filename = str(getattr(upload, "filename", "") or "")
        content = await upload.read()
    return filename, content


def _knowledge_download_response(content, filename, media_type):
    from fastapi.responses import Response
    from urllib.parse import quote
    safe = str(filename or "download").replace('"', "").replace("\r", "").replace("\n", "")
    return Response(
        content=content,
        media_type=media_type or "application/octet-stream",
        headers={
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(safe),
            "Cache-Control": "no-store",
        },
    )


def _download_bitable_media(file_token: str):
    """从飞书取回附件原文件。"""
    import urllib.error as _ue
    import urllib.request as _ur
    from app.knowledge_submissions import safe_file_token
    token = safe_file_token(file_token)
    if not token:
        raise RuntimeError("文件暂时无法下载")
    request = _ur.Request(
        f"https://open.feishu.cn/open-apis/drive/v1/medias/{token}/download",
        headers={"Authorization": f"Bearer {_feishu_token()}"},
        method="GET",
    )
    try:
        with _ur.urlopen(request, timeout=60) as response:
            content = response.read()
            media_type = response.headers.get("Content-Type") or "application/octet-stream"
    except _ue.HTTPError as exc:
        raise RuntimeError("文件暂时无法下载") from exc
    if not content or content[:1] == b"{":
        raise RuntimeError("文件暂时无法下载")
    return content, media_type


def _download_external_file(url: str):
    import urllib.request as _ur
    from app.knowledge_submissions import external_download_allowed
    target = str(url or "").strip()
    if not external_download_allowed(target):
        raise RuntimeError("文件暂时无法下载")
    request = _ur.Request(target, method="GET")
    try:
        with _ur.urlopen(request, timeout=30) as response:
            content = response.read(20 * 1024 * 1024 + 1)
            media_type = response.headers.get("Content-Type") or "application/octet-stream"
    except Exception as exc:
        raise RuntimeError("文件暂时无法下载") from exc
    if not content or len(content) > 20 * 1024 * 1024:
        raise RuntimeError("文件暂时无法下载")
    return content, media_type


def _read_local_logo(filename: str):
    name = str(filename or "").strip()
    if name not in ("rhc-logo-full.png", "rhc-logo-mark.png"):
        raise RuntimeError("文件暂时无法下载")
    roots = []
    if static_dir:
        roots.append(static_dir)
    roots.append(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "frontend"))
    roots.append(os.path.join(os.path.dirname(__file__), "frontend"))
    for root in roots:
        path = os.path.join(root, "assets", name)
        if os.path.isfile(path):
            with open(path, "rb") as handle:
                return handle.read(), "image/png"
    raise RuntimeError("文件暂时无法下载")


def _attachment_token(row):
    files = (row or {}).get("附件") or []
    if not isinstance(files, list):
        return "", ""
    for item in files:
        if isinstance(item, dict) and str(item.get("file_token") or "").strip():
            return str(item.get("file_token")).strip(), str(item.get("name") or "").strip()
    return "", ""


def _update_knowledge_product(record_id: str, fields: dict):
    """只更新知识中心允许改的产品字段。不改型号，不改价格档。"""
    allowed = {
        "product_name_cn",
        "product_name",
        "category",
        "main_selling_point",
        "animal_weight_range",
        "tidal_volume",
        "screen",
        "driving_mechanism",
        "certifications",
        "ventilation_modes",
        "monitoring_params",
        "species",
        "application_scenarios",
        "tech_specs",
        "product_image_url",
    }
    payload = {key: fields[key] for key in allowed if key in fields}
    if "product_model" in payload or "price_tier" in payload:
        raise RuntimeError("不能改型号或价格档")
    for key in _PRODUCT_MULTISELECT_KEYS:
        if key not in payload:
            continue
        options = _multiselect_options(payload[key])
        if options is not None:
            payload[key] = options
        else:
            payload.pop(key, None)
    resp = _feishu_api(
        "PUT",
        f"/bitable/v1/apps/{FEISHU_ATK}/tables/{FEISHU_TID}/records/{record_id}",
        {"fields": payload},
    )
    if resp.get("code") not in (0, None):
        raise RuntimeError(resp.get("msg") or "产品保存失败")
    _invalidate_products_cache()


def _knowledge_product_models():
    models = []
    page_token = None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{FEISHU_TID}/records?page_size=500"
        if page_token:
            path += f"&page_token={page_token}"
        resp = _feishu_api("GET", path, timeout=20)
        data = resp.get("data") or {}
        for item in data.get("items") or []:
            fields = item.get("fields") or {}
            model = _tv(fields.get("product_model")).strip()
            if model:
                models.append(model)
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
        if not page_token:
            break
    return models


# 产品表这4列是多选字段(type=4)：写入必须给选项数组，读回也是数组
_PRODUCT_MULTISELECT_KEYS = ("screen", "ventilation_modes", "driving_mechanism", "certifications")

def _multiselect_options(value):
    """多选列写库前把逗号分隔文本转成选项数组（空串返回 None 表示不写）。"""
    text = _tv(value).strip()
    if not text:
        return None
    options = [p.strip() for p in re.split(r"[,\uFF0C\u3001;\uFF1B]+", text) if p.strip()]
    return options or None


_PRODUCT_EXTRA_COLUMNS = (
    "ventilation_modes",
    "monitoring_params",
    "species",
    "application_scenarios",
    "tech_specs",
)


def _ensure_product_extra_columns():
    """产品表缺新规格列时自动补建（幂等）。建过就跳过，列全在时 1 次轻请求。"""
    try:
        names = _product_table_field_names()
    except Exception as exc:
        print(f"[knowledge] 产品列读取失败（跳过补建）: {exc}")
        return
    for name in _PRODUCT_EXTRA_COLUMNS:
        if name in names:
            continue
        try:
            resp = _feishu_api(
                "POST",
                f"/bitable/v1/apps/{FEISHU_ATK}/tables/{FEISHU_TID}/fields",
                {"field_name": name, "type": 1})
            if resp.get("code") not in (0, None):
                print(f"[knowledge] 产品列 {name} 建列失败: {resp.get('msg')}")
        except Exception as exc:
            print(f"[knowledge] 产品列 {name} 建列异常: {exc}")


def _product_table_field_names() -> set:
    """产品表当前列名集合。"""
    names = set()
    page_token = None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{FEISHU_TID}/fields?page_size=100"
        if page_token:
            path += f"&page_token={page_token}"
        resp = _feishu_api("GET", path, timeout=20)
        data = resp.get("data") or {}
        for item in data.get("items") or []:
            names.add(str(item.get("field_name") or ""))
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
        if not page_token:
            break
    return names


def _create_knowledge_product(fields: dict):
    """知识中心新增产品。只写允许字段，不写价格档。"""
    allowed = {
        "product_model",
        "product_name_cn",
        "product_name",
        "category",
        "main_selling_point",
        "animal_weight_range",
        "tidal_volume",
        "screen",
        "driving_mechanism",
        "certifications",
        "ventilation_modes",
        "monitoring_params",
        "species",
        "application_scenarios",
        "tech_specs",
        "product_image_url",
        "status",
    }
    payload = {key: fields[key] for key in allowed if key in fields}
    if "price_tier" in payload:
        raise RuntimeError("不能改型号或价格档")
    for key in _PRODUCT_MULTISELECT_KEYS:
        if key not in payload:
            continue
        options = _multiselect_options(payload[key])
        if options is not None:
            payload[key] = options
        else:
            payload.pop(key, None)
    resp = _feishu_api(
        "POST",
        f"/bitable/v1/apps/{FEISHU_ATK}/tables/{FEISHU_TID}/records",
        {"fields": payload},
    )
    rec = ((resp.get("data") or {}).get("record") or {}).get("record_id") or ""
    if resp.get("code") not in (0, None) or not rec:
        raise RuntimeError(resp.get("msg") or "产品保存失败")
    _invalidate_products_cache()
    return rec


def _delete_knowledge_record(record_id: str):
    from app.knowledge_submissions import TABLE_NAME, field_schema
    tid = _ensure_named_table(TABLE_NAME, field_schema())
    resp = _feishu_api(
        "DELETE",
        f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
    )
    if resp.get("code") not in (0, None):
        raise RuntimeError(resp.get("msg") or "删除失败")


@app.put("/api/knowledge/products/{record_id}")
async def api_knowledge_product_edit(record_id: str, request: Request):
    """系统管理员编辑产品。图片先上传飞书，失败则不写产品表。"""
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import KnowledgeError, prepare_product_edit
    form = await request.form()
    payload = {key: form.get(key) or "" for key in (
        "product_name", "product_name_en", "main_selling_point", "animal_weight_range",
        "tidal_volume", "screen", "driving_mechanism", "certifications",
        "ventilation_modes", "monitoring_params", "species", "application_scenarios", "tech_specs",
        "产品类型", "产品类型英文", "核心卖点", "适用体重", "潮气量", "屏幕", "驱动方式", "认证",
        "通气模式", "监测参数", "适用动物", "应用场景", "电气参数",
    )}
    filename, content = await _knowledge_form_file(form)
    try:
        prepared = prepare_product_edit(user_info, payload, filename=filename, size=len(content))
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    fields = dict(prepared["fields"])
    if prepared["needs_upload"]:
        try:
            file_token = _upload_bitable_media(filename, content)
        except Exception as exc:
            print(f"[knowledge] 产品图片上传失败: {exc}")
            return JSONResponse({"ok": False, "message": "附件上传失败"}, status_code=502)
        fields["product_image_url"] = "/api/knowledge/media/" + file_token
    _ensure_product_extra_columns()
    try:
        _update_knowledge_product(record_id, fields)
    except Exception as exc:
        print(f"[knowledge] 产品保存失败: {exc}")
        return JSONResponse({"ok": False, "message": f"保存失败：{exc}"}, status_code=502)
    _invalidate_products_cache()
    return {"ok": True}


@app.post("/api/knowledge/products")
async def api_knowledge_product_create(request: Request):
    """系统管理员新增产品档案。直接写入产品表，不走反馈审核。"""
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import KnowledgeError, prepare_product_create
    form = await request.form()
    payload = {key: form.get(key) or "" for key in (
        "product_model", "product_name", "product_name_en", "category", "main_selling_point", "animal_weight_range",
        "tidal_volume", "screen", "driving_mechanism", "certifications",
        "ventilation_modes", "monitoring_params", "species", "application_scenarios", "tech_specs",
        "型号", "产品类型", "产品类型英文", "核心卖点", "适用体重", "潮气量", "屏幕", "驱动方式", "认证",
        "通气模式", "监测参数", "适用动物", "应用场景", "电气参数",
    )}
    filename, content = await _knowledge_form_file(form)
    try:
        models = _knowledge_product_models()
    except Exception as exc:
        print(f"[knowledge] 读取产品型号失败: {exc}")
        return JSONResponse({"ok": False, "message": f"读取失败：{exc}"}, status_code=502)
    try:
        prepared = prepare_product_create(
            user_info, payload, filename=filename, size=len(content), existing_models=models)
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    _ensure_product_extra_columns()
    fields = dict(prepared["fields"])
    fields["status"] = "active"
    if prepared["needs_upload"]:
        try:
            file_token = _upload_bitable_media(filename, content)
        except Exception as exc:
            print(f"[knowledge] 产品图片上传失败: {exc}")
            return JSONResponse({"ok": False, "message": "附件上传失败"}, status_code=502)
        fields["product_image_url"] = "/api/knowledge/media/" + file_token
    try:
        record_id = _create_knowledge_product(fields)
    except Exception as exc:
        print(f"[knowledge] 新增产品失败: {exc}")
        return JSONResponse({"ok": False, "message": f"保存失败：{exc}"}, status_code=502)
    _invalidate_products_cache()
    return {"ok": True, "record_id": record_id}

@app.delete("/api/knowledge/products/{record_id}")
async def api_knowledge_product_delete(record_id: str, request: Request):
    """系统管理员删除产品档案。删除后失效产品API缓存。"""
    user_info, err = _knowledge_actor(request)

@app.post("/api/knowledge/products/sync-categories")
async def api_knowledge_product_sync_categories(request: Request):
    """系统管理员一键分类同步：按型号映射把 category 统一成一级分类名。

    幂等：category 已正确的记录跳过；未命中映射的记录不动；
    全部失败/部分失败时返回明细，已成功的不回滚。
    """
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import KnowledgeError, require_sysadmin_edit
    try:
        require_sysadmin_edit(user_info)
    except KnowledgeError as exc:
        return _knowledge_error(exc)

    # 型号 -> 一级分类名（与前端 PRODUCT_GROUPS 分组体系一致）
    model_to_category = {
        "X55VET": "动物麻醉解决方案", "M800": "动物麻醉解决方案",
        "V5 Plus": "麻醉设备", "V5": "麻醉设备", "X35VET": "麻醉设备", "V3": "麻醉设备",
        "CV50": "麻醉设备", "CV50pro": "麻醉设备", "V3 MRI": "麻醉设备", "L800": "麻醉设备",
        "Q800": "麻醉设备", "TX8T1": "麻醉设备", "TX8": "麻醉设备", "T1": "麻醉设备", "X8": "麻醉设备",
        "QV10": "呼吸治疗设备",
        "DC50": "配套设备", "DB15S": "配套设备", "RNPet 12E": "配套设备",
        "SA Series": "配套设备", "SP Series": "配套设备", "3L/5L 氧气源": "配套设备",
    }

    import urllib.request as _ur
    _tk = _feishu_token()
    _all = []
    _pt = None
    while True:
        _u = f"https://open.feishu.cn/open-apis/bitable/v1/apps/{FEISHU_ATK}/tables/{FEISHU_TID}/records?page_size=500"
        if _pt:
            _u += f"&page_token={_pt}"
        _rq = _ur.Request(_u, headers={"Authorization": f"Bearer {_tk}"})
        with _ur.urlopen(_rq, timeout=15) as r:
            _d = json.loads(r.read())
        _all.extend(_d.get("data", {}).get("items", []))
        if not _d.get("data", {}).get("has_more"):
            break
        _pt = _d.get("data", {}).get("page_token")

    def _tv(v):
        if v is None:
            return ""
        if isinstance(v, list):
            return ", ".join(str(x.get("text", x) if isinstance(x, dict) else x) for x in v)
        if isinstance(v, dict):
            return v.get("text", str(v))
        return str(v)

    updated, skipped, errors = [], 0, []
    for it in _all:
        record_id = it.get("record_id", "")
        fl = it.get("fields", {})
        model = _tv(fl.get("product_model", "")).strip()
        target = model_to_category.get(model)
        if not target:
            continue  # 未命中映射：不盲改，留给人工判断
        if _tv(fl.get("category", "")).strip() == target:
            skipped += 1
            continue
        try:
            resp = _feishu_api(
                "PUT",
                f"/bitable/v1/apps/{FEISHU_ATK}/tables/{FEISHU_TID}/records/{record_id}",
                {"fields": {"category": target}},
            )
            if resp.get("code") not in (0, None):
                errors.append({"model": model, "message": resp.get("msg") or "写入失败"})
                continue
            updated.append({"model": model, "category": target})
        except Exception as exc:
            errors.append({"model": model, "message": str(exc)})
    _invalidate_products_cache()
    return {"ok": True, "total": len(_all), "updated": updated, "updated_count": len(updated),
            "skipped": skipped, "errors": errors}


    if err:
        return err
    from app.knowledge_submissions import KnowledgeError, require_sysadmin_edit
    try:
        require_sysadmin_edit(user_info)
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    import urllib.request as _ur
    try:
        rq = _ur.Request(
            f"https://open.feishu.cn/open-apis/bitable/v1/apps/{FEISHU_ATK}/tables/{FEISHU_TID}/records/{record_id}",
            headers=_feishu_headers(), method="DELETE")
        with _ur.urlopen(rq, timeout=15) as r:
            json.loads(r.read())
    except Exception as exc:
        print(f"[knowledge] 产品删除失败: {exc}")
        return JSONResponse({"ok": False, "message": f"删除失败：{exc}"}, status_code=502)
    _invalidate_products_cache()
    return {"ok": True}



@app.get("/api/knowledge/media/{file_token}")
async def api_knowledge_media(file_token: str):
    """产品图展示用。知识中心仍读取产品记录里的图片地址。"""
    token = str(file_token or "").strip()
    if not token or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for ch in token):
        return JSONResponse({"ok": False, "message": "文件暂时无法下载"}, status_code=404)
    try:
        content, media_type = _download_bitable_media(token)
    except Exception as exc:
        print(f"[knowledge] 读取产品图失败: {exc}")
        return JSONResponse({"ok": False, "message": "文件暂时无法下载"}, status_code=502)
    from fastapi.responses import Response
    return Response(content=content, media_type=media_type, headers={"Cache-Control": "private, max-age=300"})


async def _save_knowledge_asset(request: Request, record_id: str = ""):
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import (
        TABLE_NAME,
        KnowledgeError,
        field_schema,
        prepare_asset_save,
        replacement_for,
    )
    form = await request.form()
    payload = {
        "类型": form.get("类型") or form.get("type") or "",
        "标题": form.get("标题") or form.get("title") or "",
        "说明": form.get("说明") or form.get("detail") or "",
        "链接": form.get("链接") or form.get("link") or "",
        "固定标识": form.get("固定标识") or form.get("fixed_key") or "",
        "关联产品": form.get("关联产品") or form.get("product_model") or "",
    }
    filename, content = await _knowledge_form_file(form)
    try:
        rows = _load_knowledge_rows()
    except Exception as exc:
        print(f"[knowledge] 读取品牌资产失败: {exc}")
        return JSONResponse({"ok": False, "message": f"读取失败：{exc}"}, status_code=502)
    existing = None
    if record_id:
        existing = next((row for row in rows if row.get("record_id") == record_id), None)
        if not existing:
            return JSONResponse({"ok": False, "message": "记录不存在"}, status_code=404)
    elif payload["固定标识"]:
        existing = replacement_for(rows, str(payload["固定标识"]).strip())
        if existing:
            record_id = existing.get("record_id") or ""
    try:
        prepared = prepare_asset_save(
            user_info, payload, filename=filename, size=len(content), existing=existing)
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    fields = dict(prepared["fields"])
    if prepared["needs_upload"]:
        try:
            file_token = _upload_bitable_media(filename, content)
        except Exception as exc:
            print(f"[knowledge] 品牌附件上传失败: {exc}")
            return JSONResponse({"ok": False, "message": "附件上传失败"}, status_code=502)
        fields["附件"] = [{"file_token": file_token}]
    elif existing:
        token, _name = _attachment_token(existing)
        if token:
            fields["附件"] = [{"file_token": token}]
    try:
        if record_id:
            _update_knowledge_record(record_id, fields)
        else:
            record_id = _append_named_record(TABLE_NAME, field_schema(), fields)
    except Exception as exc:
        print(f"[knowledge] 品牌资产保存失败: {exc}")
        return JSONResponse({"ok": False, "message": f"保存失败：{exc}"}, status_code=502)
    return {"ok": True, "record_id": record_id}


@app.post("/api/knowledge/assets")
async def api_knowledge_asset_create(request: Request):
    """系统管理员新增品牌资产，保存后直接生效。"""
    return await _save_knowledge_asset(request)


@app.put("/api/knowledge/assets/{record_id}")
async def api_knowledge_asset_update(record_id: str, request: Request):
    """系统管理员编辑品牌资产。"""
    return await _save_knowledge_asset(request, record_id)


@app.delete("/api/knowledge/assets/fixed-logo/{fixed_key}")
async def api_knowledge_fixed_logo_delete(fixed_key: str, request: Request):
    """删除预置Logo：写LogoDel标记记录，品牌资产页隐藏该卡片；站点门面文件不动。"""
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import (
        FIXED_LOGO_KEYS as _FK,
        KnowledgeError as _KE,
    )
    if fixed_key not in _FK:
        return JSONResponse({"ok": False, "message": "预置Logo不存在"}, status_code=404)
    try:
        from app.knowledge_submissions import require_sysadmin_edit
        require_sysadmin_edit(user_info)
    except _KE as exc:
        return _knowledge_error(exc)
    # 已有标记则幂等返回
    existing = next(
        (row for row in _load_knowledge_rows()
         if str(row.get("类型") or "").strip() == "LogoDel"
         and str(row.get("关联产品") or "").strip() == fixed_key),
        None,
    )
    if existing:
        return {"ok": True}
    # 同时清掉该预置Logo的覆写记录（换图记录），彻底回到"已删除"态
    for row in _load_knowledge_rows():
        if (str(row.get("类型") or "").strip() == "Logo"
                and str(row.get("关联产品") or "").strip() == fixed_key):
            try:
                _delete_knowledge_record(row.get("record_id"))
            except Exception as exc:
                print(f"[knowledge] 清理预置Logo覆写失败: {exc}")
    try:
        import datetime as _dt
        from app.knowledge_submissions import TABLE_NAME as _TN, field_schema as _FS
        _stamp = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
        fields = {
            "类型": "LogoDel",
            "关联产品": fixed_key,
            "标题": "预置Logo删除标记",
            "说明": fixed_key,
            "链接": "",
            "提交人账号": str((user_info or {}).get("username") or ""),
            "提交人姓名": _auth_display_name(user_info),
            "提交时间": _stamp,
            "状态": "已通过",
            "审核人账号": str((user_info or {}).get("username") or ""),
            "审核人姓名": _auth_display_name(user_info),
            "审核时间": _stamp,
            "退回原因": "",
        }
        _append_named_record(_TN, _FS(), fields)
    except Exception as exc:
        print(f"[knowledge] 写入删除标记失败: {exc}")
        return JSONResponse({"ok": False, "message": f"删除失败：{exc}"}, status_code=502)
    return {"ok": True}


@app.post("/api/knowledge/assets/fixed-logo/{fixed_key}/restore")
async def api_knowledge_fixed_logo_restore(fixed_key: str, request: Request):
    """恢复已删除的预置Logo：清掉LogoDel标记，预置卡片重新显示。"""
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import (
        FIXED_LOGO_KEYS as _FK,
        KnowledgeError as _KE,
    )
    if fixed_key not in _FK:
        return JSONResponse({"ok": False, "message": "预置Logo不存在"}, status_code=404)
    try:
        from app.knowledge_submissions import require_sysadmin_edit
        require_sysadmin_edit(user_info)
    except _KE as exc:
        return _knowledge_error(exc)
    for row in _load_knowledge_rows():
        if (str(row.get("类型") or "").strip() == "LogoDel"
                and str(row.get("关联产品") or "").strip() == fixed_key):
            try:
                _delete_knowledge_record(row.get("record_id"))
            except Exception as exc:
                print(f"[knowledge] 清除删除标记失败: {exc}")
    return {"ok": True}


@app.delete("/api/knowledge/assets/{record_id}")
async def api_knowledge_asset_delete(record_id: str, request: Request):
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import KnowledgeError, prepare_asset_delete
    try:
        current = next(
            (row for row in _load_knowledge_rows() if row.get("record_id") == record_id),
            None,
        )
    except Exception as exc:
        print(f"[knowledge] 读取品牌资产失败: {exc}")
        return JSONResponse({"ok": False, "message": f"读取失败：{exc}"}, status_code=502)
    if not current:
        return JSONResponse({"ok": False, "message": "记录不存在"}, status_code=404)
    try:
        prepare_asset_delete(user_info, current)
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    try:
        _delete_knowledge_record(record_id)
    except Exception as exc:
        print(f"[knowledge] 删除品牌资产失败: {exc}")
        return JSONResponse({"ok": False, "message": f"删除失败：{exc}"}, status_code=502)
    return {"ok": True}


def _knowledge_download_failed():
    return JSONResponse({"ok": False, "message": "文件暂时无法下载"}, status_code=502)


@app.get("/api/knowledge/download/logo/{logo_id}")
async def api_knowledge_download_logo(logo_id: str, request: Request):
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import KnowledgeError, download_guard, plan_logo_download
    try:
        download_guard(user_info, "Logo")
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    try:
        rows = _load_knowledge_rows()
        plan = plan_logo_download(logo_id, rows)
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    except Exception as exc:
        print(f"[knowledge] 读取 Logo 失败: {exc}")
        return _knowledge_download_failed()
    try:
        if plan["source"] == "feishu":
            content, media_type = _download_bitable_media(plan["file_token"])
        elif plan["source"] == "local":
            content, media_type = _read_local_logo(plan["filename"])
        elif plan["source"] == "fixed":
            content, media_type = _download_external_file(plan["url"])
        else:
            raise RuntimeError("文件暂时无法下载")
    except Exception as exc:
        print(f"[knowledge] Logo 下载失败: {exc}")
        return _knowledge_download_failed()
    return _knowledge_download_response(content, plan["name"], media_type)


@app.get("/api/knowledge/download/certificate/{record_id}")
async def api_knowledge_download_certificate(record_id: str, request: Request):
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import KnowledgeError, download_guard
    try:
        download_guard(user_info, "质量认证")
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    try:
        current = next(
            (row for row in _load_knowledge_rows() if row.get("record_id") == record_id),
            None,
        )
    except Exception as exc:
        print(f"[knowledge] 读取证书失败: {exc}")
        return _knowledge_download_failed()
    if not current or current.get("类型") != "质量认证" or current.get("状态") != "已通过":
        return JSONResponse({"ok": False, "message": "记录不存在"}, status_code=404)
    from app.knowledge_submissions import KnowledgeError, plan_certificate_download
    try:
        plan = plan_certificate_download(current)
        content, media_type = _download_bitable_media(plan["file_token"])
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    except Exception as exc:
        print(f"[knowledge] 证书下载失败: {exc}")
        return _knowledge_download_failed()
    return _knowledge_download_response(content, plan["name"], media_type)


@app.get("/api/knowledge/download/promo/{record_id}")
async def api_knowledge_download_promo(record_id: str, request: Request):
    """已发布宣传素材只下载该记录的飞书附件，不跟随链接。"""
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import KnowledgeError, download_guard, plan_promo_download
    try:
        download_guard(user_info, "宣传素材")
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    try:
        current = next(
            (row for row in _load_knowledge_rows() if row.get("record_id") == record_id),
            None,
        )
    except Exception as exc:
        print(f"[knowledge] 读取宣传素材失败: {exc}")
        return _knowledge_download_failed()
    if not current:
        return JSONResponse({"ok": False, "message": "记录不存在"}, status_code=404)
    try:
        plan = plan_promo_download(current)
        content, media_type = _download_bitable_media(plan["file_token"])
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    except Exception as exc:
        print(f"[knowledge] 宣传素材下载失败: {exc}")
        return _knowledge_download_failed()
    return _knowledge_download_response(content, plan["name"], media_type)


@app.get("/api/knowledge/download/case/{record_id}")
async def api_knowledge_download_case(record_id: str, request: Request):
    user_info, err = _knowledge_actor(request)
    if err:
        return err
    from app.knowledge_submissions import KnowledgeError, download_guard
    try:
        download_guard(user_info, "客户案例")
    except KnowledgeError as exc:
        return _knowledge_error(exc)
    return JSONResponse({"ok": False, "message": "客户案例不提供下载"}, status_code=403)


def _delete_lead_record(record_id: str, tid: str = "") -> bool:
    tid = tid or _ensure_leads_table()
    resp = _feishu_api(
        "POST",
        f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/batch_delete",
        {"records": [record_id]})
    if resp.get("code") not in (0, None):
        return False
    _invalidate_leads_cache()
    return True


def _lead_domain(fields: dict) -> str:
    website = str(_tv(fields.get("官网")) or "").strip()
    source = str(_tv(fields.get("搜索来源")) or "").strip()
    return _registrable_domain(website) or _registrable_domain(source)


def _pending_review_or_error(fields):
    if fields is None:
        return JSONResponse({"ok": False, "message": "线索不存在"}, status_code=404)
    result = str(_tv(fields.get("反馈结果")) or "").strip()
    if result not in ("无效", "存疑"):
        return JSONResponse({"ok": False, "message": "该线索不在待审"}, status_code=400)
    if str(_tv(fields.get("审核状态")) or "").strip():
        return JSONResponse({"ok": False, "message": "该反馈已审核"}, status_code=409)
    return None


def _confirm_invalid_lead(record_id: str, fields: dict, user_info, tid: str) -> dict:
    domain = _lead_domain(fields)
    company = str(_tv(fields.get("公司/机构")) or "").strip()
    source = str(_tv(fields.get("搜索来源")) or "").strip()
    website = str(_tv(fields.get("官网")) or "").strip()
    now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    _append_named_record(INVALID_POOL_TABLE, INVALID_POOL_FIELDS, {
        "来源": "人工确认",
        "搜索来源": source or website,
        "域名": domain,
        "判型": str(_tv(fields.get("判型结果")) or "").strip(),
        "地区": str(_tv(fields.get("地区")) or "").strip(),
        "地区置信": str(_tv(fields.get("地区置信")) or "").strip(),
        "反馈销售": str(_tv(fields.get("反馈销售")) or "").strip() or _auth_display_name(user_info),
        "驳回原因": str(_tv(fields.get("驳回原因")) or "").strip() or str(_tv(fields.get("反馈原因")) or "").strip(),
        "反馈时间": str(_tv(fields.get("反馈时间")) or "").strip() or now,
        "入池时间": str(_tv(fields.get("入池时间")) or "").strip(),
    })
    from app.account_market import region_skips_exclusion
    region = str(_tv(fields.get("地区")) or "").strip()
    blacklisted = False
    if (company or domain) and not region_skips_exclusion(region):
        from app import business
        business.add_exclusion(company, domain, "人工确认")
        blacklisted = True
    if not _delete_lead_record(record_id, tid):
        raise RuntimeError("主表删除失败")
    return {"ok": True, "action": "确认无效", "domain": domain, "blacklisted": blacklisted}


def _restore_valid_lead(record_id: str, fields: dict, user_info, country: str):
    region = str(_tv(fields.get("地区")) or "").strip()
    if _region_needs_country(region):
        chosen = _review_country_value(country)
        if not chosen:
            return JSONResponse({
                "ok": False,
                "needs_country": True,
                "region": region or "其他 - 未知",
                "countries": _review_countries(),
                "message": "请选择国家后再回池",
            })
    else:
        chosen = ""
    now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    updates = {
        "认领状态": "未认领",
        "认领人": "",
        "认领时间": "",
        "反馈结果": "",
        "反馈原因": "",
        "反馈时间": "",
        "审核状态": "打回有效",
        "审核动作": "打回有效",
        "审核人": _auth_display_name(user_info),
        "审核时间": now,
        "驳回原因": "",
    }
    if chosen:
        stored = _format_lead_region(chosen)
        original = region or "其他 - 未知"
        updates["地区"] = stored
        updates["地区对照"] = f"{stored} vs {original}"
        updates["地区置信"] = "人工确认"
    if not _update_leads_record(record_id, updates):
        return JSONResponse({"ok": False, "message": "打回有效失败"}, status_code=502)
    return {"ok": True, "action": "打回有效", "region": updates.get("地区", region), "compare": updates.get("地区对照", "")}


_prod_lead_fields_ready = False
_CONFIDENCE_SORT = {"中": 0, "低": 1, "无": 2}


def _production_leads_table_id() -> str:
    """与信号池、认领、反馈同一张表。有 FEISHU_LEADS_TABLE_ID 就用它，否则按表名查找。"""
    return _ensure_leads_table()


def _ensure_production_lead_fields() -> str:
    global _prod_lead_fields_ready
    tid = _production_leads_table_id()
    if not _prod_lead_fields_ready:
        _ensure_leads_fields(tid)
        _prod_lead_fields_ready = True
    return tid


def _read_lead_on(tid: str, record_id: str):
    try:
        resp = _feishu_api(
            "GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}")
    except Exception:
        return None
    record = ((resp.get("data") or {}).get("record") or {})
    if not record.get("record_id"):
        return None
    return record.get("fields") or {}


def _write_lead_on(tid: str, record_id: str, fields: dict) -> bool:
    try:
        resp = _feishu_api(
            "PUT", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
            {"fields": fields})
    except Exception as exc:
        print(f"[leads] 写入商机线索失败 {record_id}: {exc}")
        return False
    if resp.get("code") not in (0, None):
        return False
    _invalidate_leads_cache()
    return True


_TABLE_LEADS_CACHE_TTL = 600
_table_leads_cache = {}
_table_leads_lock = threading.Lock()


def _invalidate_table_leads_cache():
    """审核台全表读缓存只放内存。写成功后立刻清空，下次读重新拉。"""
    with _table_leads_lock:
        _table_leads_cache.clear()


def _cached_table_leads(tid: str):
    """返回 (records, from_cache)。过期或不存在时重新拉全表并落缓存。
    拉表期间占着锁，同时进来的请求等这一轮写进缓存，避免进页双请求各打一遍飞书。"""
    with _table_leads_lock:
        now = time.time()
        entry = _table_leads_cache.get(tid)
        if entry and now - entry["ts"] < _TABLE_LEADS_CACHE_TTL:
            return list(entry["data"]), True
        rows = _fetch_table_leads(tid)
        _table_leads_cache[tid] = {"data": rows, "ts": time.time()}
        return list(rows), False


def _fetch_table_leads(tid: str) -> list:
    items = []
    page_token = None
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=500"
        if page_token:
            path += f"&page_token={page_token}"
        resp = _feishu_api("GET", path, timeout=20)
        data = resp.get("data") or {}
        for item in data.get("items") or []:
            items.append(_norm_lead_record(item))
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
        if not page_token:
            break
    return items


def _confidence_rank(value: str) -> int:
    text = (value or "").strip()
    if not text:
        text = "无"
    return _CONFIDENCE_SORT.get(text, 3)


def _production_lead_or_reject(record_id: str):
    try:
        tid = _ensure_production_lead_fields()
    except Exception as exc:
        return "", None, JSONResponse(
            {"ok": False, "message": f"商机线索表不可用：{exc}"}, status_code=502)
    fields = _read_lead_on(tid, record_id)
    if fields is None:
        return tid, None, JSONResponse(
            {"ok": False, "message": "记录不在商机线索表，已拒绝"}, status_code=403)
    return tid, fields, None


class RegionConfirmRequest(BaseModel):
    country: str = ""


@app.get("/api/leads/region-queue")
async def api_region_queue(request: Request):
    """进不了销售信号库的补判队列。中置信优先，同档按入池时间倒序。管理员和系统管理员可打开。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reviewer_or_403(user_info)
    if blocked:
        return blocked
    started = time.perf_counter()
    try:
        tid = _ensure_production_lead_fields()
        leads, _from_cache = _cached_table_leads(tid)
        accounts = _account_rows(_get_users())
    except Exception as exc:
        return JSONResponse({"ok": False, "message": f"读取补判队列失败：{exc}"}, status_code=502)
    from app.account_market import lead_in_region_queue
    unknown = [ld for ld in leads if lead_in_region_queue(ld, accounts)]
    unknown.sort(key=lambda ld: (ld.get("入池时间") or "0000"), reverse=True)
    unknown.sort(key=lambda ld: _confidence_rank(ld.get("地区置信")))
    today = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d")
    done_today = 0
    for ld in leads:
        stamp = str(ld.get("人工确认时间") or "").strip()
        if stamp.startswith(today):
            done_today += 1
    items = []
    for ld in unknown:
        website = str(ld.get("官网") or "").strip()
        source = str(ld.get("搜索来源") or "").strip()
        confidence = str(ld.get("地区置信") or "").strip() or "无"
        items.append({
            "record_id": ld.get("record_id") or "",
            "域名": _registrable_domain(website) or _registrable_domain(source),
            "判型结果": ld.get("判型结果") or "",
            "地区置信": confidence,
            "搜索来源": source or website,
            "官网": website,
            "入池时间": ld.get("入池时间") or "",
            "地区": ld.get("地区") or "",
        })
    return {
        "ok": True,
        "items": items,
        "remaining": len(items),
        "today_done": done_today,
        "countries": _review_countries(),
        "elapsed_ms": int((time.perf_counter() - started) * 1000),
    }


@app.post("/api/leads/{record_id}/region-confirm")
async def api_region_confirm(record_id: str, req: RegionConfirmRequest, request: Request):
    """补判地区：可以改写已经有国家的线索。认领人和反馈结果保持空。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reviewer_or_403(user_info)
    if blocked:
        return blocked
    chosen = _review_country_value(req.country or "")
    if not chosen:
        return JSONResponse({"ok": False, "message": "请选择国家"}, status_code=400)
    tid, fields, rejected = _production_lead_or_reject(record_id)
    if rejected:
        return rejected
    now = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
    stored = _format_lead_region(chosen)
    updates = {
        "地区": stored,
        "地区置信": "人工确认",
        "人工确认时间": now,
        "确认人": _auth_display_name(user_info),
        "认领状态": "未认领",
        "认领人": "",
        "认领时间": "",
        "反馈结果": "",
    }
    if not _write_lead_on(tid, record_id, updates):
        return JSONResponse({"ok": False, "message": "补判地区失败"}, status_code=502)
    _record_operation(user_info, "补判", record_id, stored)
    return {"ok": True, "region": stored, "confidence": "人工确认", "time": now}


@app.post("/api/leads/{record_id}/region-undo")
async def api_region_undo(record_id: str, request: Request):
    """撤销补判：只接受商机线索表里已有人工确认时间、且地区已不再未知的记录。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reviewer_or_403(user_info)
    if blocked:
        return blocked
    tid, fields, rejected = _production_lead_or_reject(record_id)
    if rejected:
        return rejected
    confirmed_at = str(_tv(fields.get("人工确认时间")) or "").strip()
    region = str(_tv(fields.get("地区")) or "").strip()
    if not confirmed_at or _region_needs_country(region):
        return JSONResponse({"ok": False, "message": "该线索没有可撤销的补判"}, status_code=409)
    updates = {
        "地区": "其他 - 未知",
        "地区置信": "无",
        "人工确认时间": "",
        "确认人": "",
        "认领状态": "未认领",
        "认领人": "",
        "认领时间": "",
    }
    if not _write_lead_on(tid, record_id, updates):
        return JSONResponse({"ok": False, "message": "撤销补判失败"}, status_code=502)
    _record_operation(user_info, "撤销补判", record_id, "其他 - 未知")
    return {"ok": True, "region": "其他 - 未知"}


@app.post("/api/leads/{record_id}/feedback-review")
async def api_lead_feedback_review(record_id: str, req: LeadReviewRequest, request: Request):
    """确认无效：写入无效沉淀池、域名进排除名单、从商机线索表删除。
    打回有效：认领状态改回未认领。地区未知时必须先选定国家，并写下地区对照。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reviewer_or_403(user_info)
    if blocked:
        return blocked
    action = (req.action or "").strip()
    if action not in ("确认无效", "打回有效"):
        return JSONResponse({"ok": False, "message": "审核动作无效"}, status_code=400)
    prod_tid = ""
    if action == "确认无效":
        prod_tid, fields, rejected = _production_lead_or_reject(record_id)
        if rejected:
            return rejected
    else:
        fields = _load_lead_fields(record_id)
    pending = _pending_review_or_error(fields)
    if pending:
        return pending
    try:
        if action == "确认无效":
            result = _confirm_invalid_lead(record_id, fields, user_info, prod_tid)
        else:
            result = _restore_valid_lead(record_id, fields, user_info, req.country or "")
    except Exception as e:
        print(f"[review] {action} 失败: {e}")
        return JSONResponse({"ok": False, "message": f"{action}失败：{e}"}, status_code=502)
    if isinstance(result, dict) and result.get("ok"):
        from app.operation_log import confirm_invalid_summary
        if action == "确认无效":
            summary = confirm_invalid_summary(bool(result.get("blacklisted")))
        else:
            summary = ""
        _record_operation(user_info, action, record_id, summary)
    return result


_claim_locks_guard = threading.Lock()
_claim_locks = {}


def _lead_market_view(fields):
    keys = ("系统排除", "认领状态", "认领人", "判型结果", "地区", "地区置信",
            "来源", "导入人", "导入归属")
    return {key: _tv((fields or {}).get(key)).strip() for key in keys}


def _signal_library_denial(user_info, fields):
    """不在当前账号信号库时返回中文错误，在库里返回 None。不写线索。"""
    from app.account_market import lead_in_signal_library
    accounts = _account_rows(_get_users())
    username = str((user_info or {}).get("username") or "").strip()
    role = canonical_role((user_info or {}).get("role"))
    if lead_in_signal_library(_lead_market_view(fields), accounts, username, role):
        return None
    return JSONResponse({"ok": False, "message": "该线索不在你的信号库"}, status_code=403)


def _claim_record_lock(record_id: str):
    with _claim_locks_guard:
        lock = _claim_locks.get(record_id)
        if lock is None:
            lock = threading.Lock()
            _claim_locks[record_id] = lock
        return lock


def _claim_lead_if_free(record_id: str, claimer: str) -> dict:
    """认领防撞。飞书批量更新没有「按字段条件更新」和 affected_rows，
    同一进程内用记录锁串行，读到认领人仍为空才写，写完再读一次确认。"""
    with _claim_record_lock(record_id):
        tid = _ensure_leads_table()
        resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}")
        rec = (resp.get("data") or {}).get("record") or {}
        if not rec:
            return {"ok": False, "conflict": False, "message": "线索不存在"}
        fields = rec.get("fields") or {}
        current_status = _tv(fields.get("认领状态"))
        current_claimer = _tv(fields.get("认领人")).strip()
        if current_status == "已认领" or current_claimer:
            return {"ok": False, "conflict": True, "message": "该信号已被认领",
                    "claimed_by": current_claimer}
        if str(_tv(fields.get("反馈结果")) or "").strip():
            return {"ok": False, "conflict": True, "message": "审核中，暂不可认领"}
        now_iso = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        _feishu_api(
            "PUT",
            f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
            {"fields": {
                "认领状态": "已认领",
                "认领人": claimer,
                "认领时间": now_iso,
                "反馈结果": "有效",
                "反馈原因": "",
                "反馈时间": now_iso[:16],
                "反馈销售": claimer,
                "审核状态": "",
                "审核动作": "",
                "审核人": "",
                "审核时间": "",
                "驳回原因": "",
            }})
        check = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}")
        got = _tv(((check.get("data") or {}).get("record") or {}).get("fields", {}).get("认领人")).strip()
        if got != claimer:
            return {"ok": False, "conflict": True, "message": "该信号已被认领",
                    "claimed_by": got}
        _invalidate_leads_cache()
        _start_claim_enrich(record_id)
        return {"ok": True, "message": "已成功认领线索", "claimer": claimer, "claim_time": now_iso}


@app.post("/api/leads/claim/{record_id}")
async def api_leads_claim_by_record(record_id: str, req: ClaimByRecordRequest, request: Request):
    """公海池认领线索（先到先得）。认领人取登录用户姓名，忽略请求体 claimer。需JWT认证。观察者只读。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    claimer = _auth_display_name(user_info)
    if not claimer:
        return JSONResponse({"ok": False, "message": "缺少认领人信息"}, status_code=400)
    fields = _load_lead_fields(record_id)
    if fields is not None:
        status = _tv(fields.get("认领状态")).strip()
        current_claimer = _tv(fields.get("认领人")).strip()
        feedback = _tv(fields.get("反馈结果")).strip()
        if not (status == "已认领" or current_claimer or feedback):
            try:
                denied = _signal_library_denial(user_info, fields)
            except Exception as e:
                print(f"[leads] 读取负责市场失败（{record_id}）: {e}")
                return JSONResponse({"ok": False, "message": f"读取负责市场失败：{e}"}, status_code=502)
            if denied:
                return denied
    try:
        result = _claim_lead_if_free(record_id, claimer)
    except Exception as e:
        print(f"[leads] 认领失败（{record_id}）: {e}")
        return JSONResponse({"ok": False, "message": f"认领失败：{e}"}, status_code=502)
    if not result.get("ok"):
        status = 409 if result.get("conflict") else 404
        return JSONResponse(
            {"ok": False, "message": result.get("message") or "该信号已被认领",
             "claimed_by": result.get("claimed_by") or ""},
            status_code=status)
    _record_operation(user_info, "认领", record_id, "")
    return result


class ReleaseByRecordRequest(BaseModel):
    releaser: str = ""


@app.post("/api/leads/release/{record_id}")
async def api_leads_release_by_record(record_id: str, req: ReleaseByRecordRequest, request: Request):
    """释放已认领线索，退回信号池。释放人取登录用户姓名，忽略请求体 releaser 与 X-Sales-Id。
    仅当前认领人本人可释放。认领信息，以及认领时写入的反馈结果（有效）、反馈原因、反馈时间、反馈销售一并清空，销售可重新判断。跟进备注、开发信与已补联系方式保留。需JWT认证。观察者只读。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    releaser = _auth_display_name(user_info)
    if not releaser:
        return JSONResponse({"ok": False, "message": "缺少认领人信息"}, status_code=400)
    try:
        tid = _ensure_leads_table()
        resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}")
        rec = resp.get("data", {}).get("record", {})
        fields = rec.get("fields", {})
        current_status = _tv(fields.get("认领状态"))
        current_claimer = _tv(fields.get("认领人"))
        if current_status != "已认领" or not current_claimer:
            return JSONResponse({"ok": False, "message": "该线索当前未被认领，无需释放"}, status_code=400)
        if releaser and current_claimer.strip() != releaser:
            return JSONResponse({"ok": False, "message": f"仅认领人（{current_claimer}）可释放该客户"}, status_code=403)
        # 释放回到认领前：清认领，并清掉认领时写下的「有效」。跟进备注、开发信、已补联系方式保留。
        _feishu_api(
            "PUT",
            f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}",
            {"fields": {
                "认领状态": "未认领",
                "认领人": "",
                "认领时间": "",
                "反馈结果": "",
                "反馈原因": "",
                "反馈时间": "",
                "反馈销售": "",
            }})
        _invalidate_leads_cache()
        _record_operation(user_info, "释放", record_id, "")
        return {"ok": True, "message": "已释放回信号池"}
    except Exception as e:
        print(f"[leads] 释放失败（{record_id}）: {e}")
        return JSONResponse({"ok": False, "message": f"释放失败：{e}"}, status_code=502)


class EnrichLeadRequest(BaseModel):
    depth: str = "light"  # "light" 或 "deep"


@app.post("/api/admin/leads/backfill-grades")
async def api_admin_backfill_grades(request: Request):
    """一次性运维：按综合评分回填历史线索「评级」。仅 admin。
    body {"apply": false} 默认干跑返回差异；{"apply": true} 才写库。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info or canonical_role(user_info.get("role")) not in MANAGER_ROLES:
        return JSONResponse({"ok": False, "message": "需要管理员权限"}, status_code=403)
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    apply = bool(body.get("apply", False))
    try:
        result = await asyncio.to_thread(backfill_lead_grades, apply)
        if apply:
            _invalidate_leads_cache()
        return {"ok": True, **result}
    except Exception as e:
        print(f"[backfill] 评级回填失败: {e}")
        return JSONResponse({"ok": False, "message": f"回填失败：{e}"}, status_code=502)


@app.post("/api/admin/leads/{record_id}/reset-score")
async def api_admin_reset_lead_score(record_id: str, request: Request):
    """一次性运维：把单条线索综合评分归位（默认 59）。仅 admin。
    只动「综合评分」+ 与其同源的「评级」，并在「跟进备注」追加一条系统留痕（给认领销售看）。
    body 可带 {"score": 59, "note": "..."}。返回变更前后对比，先 dry 看、确认后才由人工调用。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info or canonical_role(user_info.get("role")) not in MANAGER_ROLES:
        return JSONResponse({"ok": False, "message": "需要管理员权限"}, status_code=403)
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    target_score = body.get("score", 59)
    try:
        target_score = int(float(target_score))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "message": "score 必须是整数"}, status_code=400)
    target_score = max(0, min(100, target_score))
    note_extra = str(body.get("note", "")).strip()
    try:
        tid = _ensure_leads_table()
        resp = _feishu_api(
            "GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}")
        rec = resp.get("data", {}).get("record", {})
        fields = rec.get("fields", {})
        if not fields:
            return JSONResponse({"ok": False, "message": "线索不存在"}, status_code=404)
        company = _tv(fields.get("公司/机构"))
        old_score_raw = _tv(fields.get("综合评分"))
        old_grade = _tv(fields.get("评级"))
        try:
            old_score = int(float(old_score_raw))
        except (TypeError, ValueError):
            old_score = None
        new_grade = _grade_from_score(target_score)
        stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")
        base_note = (f"[{stamp} 系统] 综合评分由 {old_score_raw or '空'} 归位为 {target_score}"
                     f"（可达性闸门59档：company+经销类买家+有官网+暂无强联系方式）；评级 {new_grade}。")
        if note_extra:
            base_note += note_extra
        old_note = _tv(fields.get("跟进备注"))
        merged_note = (old_note + "\n" + base_note).strip() if old_note else base_note
        _update_leads_record(record_id, {
            "综合评分": target_score,
            "评级": new_grade,
            "跟进备注": merged_note[:5000],
        })
        _invalidate_leads_cache()
        return {
            "ok": True, "record_id": record_id, "company": company,
            "before": {"score": old_score, "grade": old_grade},
            "after": {"score": target_score, "grade": new_grade},
            "claimer": _tv(fields.get("认领人")),
            "note_appended": base_note,
        }
    except Exception as e:
        print(f"[admin] 线索分数归位失败: {e}")
        return JSONResponse({"ok": False, "message": f"归位失败：{e}"}, status_code=502)


@app.get("/api/admin/brave-breaker")
async def api_brave_breaker_status(request: Request):
    """查看 Brave 熔断状态（仅 admin）。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info or canonical_role(user_info.get("role")) not in MANAGER_ROLES:
        return JSONResponse({"ok": False, "message": "需要管理员权限"}, status_code=403)
    try:
        from app import business
        scheduled_enabled = business.switch_enabled("ENABLE_SCHEDULED_SEARCH")
    except Exception:
        scheduled_enabled = os.environ.get(
            "ENABLE_SCHEDULED_SEARCH", "").strip().lower() in ("1", "true", "yes", "on")
    return {"ok": True, "breaker": dict(_brave_breaker),
            "scheduled_enabled": scheduled_enabled}


@app.post("/api/admin/brave-breaker/reset")
async def api_brave_breaker_reset(request: Request):
    """人工复位 Brave 熔断（充值后点「强制跑一轮」前调用，仅 admin）。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info or canonical_role(user_info.get("role")) not in MANAGER_ROLES:
        return JSONResponse({"ok": False, "message": "需要管理员权限"}, status_code=403)
    before = dict(_brave_breaker)
    reset_brave_breaker()
    return {"ok": True, "before": before, "after": dict(_brave_breaker)}


@app.post("/api/leads/{record_id}/enrich")
async def api_leads_enrich(record_id: str, req: Optional[EnrichLeadRequest] = None, request: Request = None):
    """手动触发单条线索补全信息。depth: light=轻补搜, deep=深度补搜。
    需JWT认证。观察者只读。公海未认领与本人认领可补全，他人已认领返回 403。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录或登录已过期"}, status_code=401)
    blocked = _reject_viewer(user_info)
    if blocked:
        return blocked
    depth = "light"
    if req:
        depth = req.depth if req.depth in ("light", "deep") else "light"
    try:
        tid = _ensure_leads_table()
        # 读取当前线索信息
        resp = _feishu_api("GET", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/{record_id}")
        rec = resp.get("data", {}).get("record", {})
        fields = rec.get("fields", {})
        company_name = _tv(fields.get("公司/机构"))
        country = _tv(fields.get("地区", "")).split(" - ")[-1] if _tv(fields.get("地区")) else ""
        website = _tv(fields.get("官网")) or _tv(fields.get("搜索来源"))
        claim_status = _tv(fields.get("认领状态")).strip()
        if claim_status == "已认领" and not _is_record_claimer(user_info, fields):
            return JSONResponse({"ok": False, "message": "该客户已被其他销售认领"}, status_code=403)
        if not company_name:
            return JSONResponse({"ok": False, "message": "线索不存在或缺少公司名称"}, status_code=400)

        if depth == "light":
            _update_leads_record(record_id, {"补搜状态": "轻补搜中"})
            enriched = await light_enrich_lead(company_name, country, website)
            light_got = bool(enriched.get("email_pattern") or enriched.get("phone")
                             or enriched.get("decision_maker") or enriched.get("linkedin"))
            if enriched.get("antibot") and not light_got:
                update_fields = {"补搜状态": "需人工补全·官网反爬"}
            else:
                update_fields = {"补搜状态": "已轻补"}
            if enriched.get("website"):
                update_fields["官网"] = enriched["website"]
            if enriched.get("industry"):
                update_fields["行业"] = enriched["industry"]
            if enriched.get("email_pattern"):
                update_fields["邮箱格式"] = _pack_emails(enriched["email_pattern"])
            if enriched.get("phone"):
                update_fields["电话"] = _pack_phones(enriched["phone"])
            if enriched.get("decision_maker"):
                update_fields["决策人"] = enriched["decision_maker"]
            if enriched.get("linkedin"):
                update_fields["LinkedIn"] = enriched["linkedin"]
            _country = enriched.get("country") or _tv(fields.get("地区", ""))
            if _country:
                update_fields["市场优先级"] = _get_market_priority(_country)
            _update_leads_record(record_id, update_fields)
            _invalidate_leads_cache()
            return {"ok": True, "message": "轻补搜完成", "data": enriched, "new_score": None,
                    "antibot": bool(enriched.get("antibot")),
                    "known_email": enriched.get("known_email", "") or ""}
        else:
            _update_leads_record(record_id, {"补搜状态": "深度补搜中"})
            deep = await deep_enrich_lead(company_name, country, website)
            found_any = bool(deep.get("decision_maker") or deep.get("linkedin")
                             or deep.get("phone") or deep.get("import_record")
                             or deep.get("email"))
            # 状态分三档：拿到信息=已深度补全；官网强反爬=需人工补全；其余=已检索未找到
            if found_any:
                enrich_status = "已深度补全"
                ret_msg = "深度补搜完成"
            elif deep.get("antibot"):
                enrich_status = "需人工补全·官网反爬"
                ret_msg = "官网有强反爬验证，自动补全无法读取，请人工到官网联系页获取"
            else:
                enrich_status = "已检索·未找到联系方式"
                ret_msg = "已检索，暂未找到决策人/LinkedIn/电话/进口记录"
            update_fields = {"补搜状态": enrich_status}
            if deep.get("decision_maker"):
                update_fields["决策人"] = deep["decision_maker"]
            if deep.get("linkedin"):
                update_fields["LinkedIn"] = deep["linkedin"]
            if deep.get("phone"):
                update_fields["电话"] = _pack_phones(deep["phone"])
            if deep.get("import_record"):
                update_fields["进口记录"] = deep["import_record"]
            # 深度补搜也回写邮箱和官网（与批量路径保持一致）
            if deep.get("email"):
                update_fields["联系邮箱"] = _pack_emails(deep["email"])
                update_fields["邮箱来源"] = website or ""
            # 官网：优先用 deep 返回值，否则用调用时传入的 website（可能来自搜索来源）
            if deep.get("website"):
                update_fields["官网"] = deep["website"]
            elif website and not _tv(fields.get("官网")):
                update_fields["官网"] = website
            _country = deep.get("country") or _tv(fields.get("地区", ""))
            if _country:
                update_fields["市场优先级"] = _get_market_priority(_country)
            _update_leads_record(record_id, update_fields)
            _invalidate_leads_cache()
            return {"ok": True, "message": ret_msg, "data": deep, "found_any": found_any,
                    "antibot": bool(deep.get("antibot")),
                    "known_email": deep.get("known_email", "") or ""}
    except Exception as e:
        print(f"[enrich] 手动补搜失败 ({record_id}): {e}")
        _update_leads_record(record_id, {"补搜状态": "补搜失败"})
        return JSONResponse({"ok": False, "message": f"补搜失败：{e}"}, status_code=502)


async def _scheduled_leads_search():
    """定时任务（维持性覆盖，默认关闭→纯手动；设环境变量 LEADS_SCHEDULED_SEARCH=1 开启）。
    Brave 熔断打开时自动跳过，避免额度到顶后空跑/烧免费引擎。"""
    now_h = datetime.now(timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')
    try:
        from app import business
        scheduled_on = business.switch_enabled("ENABLE_SCHEDULED_SEARCH")
    except Exception:
        scheduled_on = os.environ.get(
            "ENABLE_SCHEDULED_SEARCH", "").strip().lower() in ("1", "true", "yes", "on")
    if not scheduled_on:
        print(f"[scheduler] {now_h} 定时搜索已关闭（纯手动模式，点「搜索新线索」触发）")
        return
    if _brave_breaker.get("open"):
        print(f"[scheduler] {now_h} Brave 熔断中（{_brave_breaker.get('reason')}），定时搜索自动跳过")
        return
    print(f"[scheduler] 定时搜索开始: {now_h}")
    global _search_task_started_at, _search_task_t0
    _search_task_started_at = datetime.now(timezone(timedelta(hours=8)))
    _search_task_t0 = time.monotonic()
    raw_leads = []
    new_leads = []
    leads_with_record_ids = []
    dedup_done = False
    domain_dropped = 0
    try:
        raw_leads = await asyncio.to_thread(_run_lead_search, 30)
        try:
            existing_leads = _fetch_leads(force_refresh=True)
        except Exception:
            existing_leads = []
        new_leads = _drop_excluded_search_leads(raw_leads)
        new_leads = _dedup_with_existing_leads(new_leads, existing_leads)
        dedup_done = True
        new_leads, domain_dropped = _drop_duplicate_domain_leads(new_leads, existing_leads)
        if not new_leads:
            print("[scheduler] 本轮搜索无新线索")
            return
        tid = _ensure_leads_table()
        now_iso = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        written = 0
        leads_with_record_ids = []
        for lead in new_leads:
            page_type = _rule_guess_page_type(
                lead.get("website", ""), lead.get("page_title", ""), lead.get("page_snippet", ""))
            buyer_type = _rule_guess_buyer_type(
                lead.get("website", ""), lead.get("page_title", ""), lead.get("page_snippet", ""))
            page_type, buyer_type = _apply_host_page_override(
                page_type, buyer_type, lead.get("website", ""))
            fields = {
                "线索标题": f"{lead.get('company_name', '')}（{lead.get('country', '')}）",
                "商机类型": "渠道动态",
                "公司/机构": lead.get("company_name", ""),
                "摘要": (lead.get("ai_suggestion", "") or "")[:2000],
                "来源": lead.get("source", "DuckDuckGo搜索")[:200],
                "搜索来源": lead.get("website", ""),
                "地区": lead.get("country", "") or "未知",
                "发布日期": now_iso[:10],
                "认领状态": "未认领",
                "认领人": "",
                "认领时间": "",
                "状态": "跟进中",
                "联系邮箱": "",
                "跟进备注": "",
                "邮箱来源": "",
                "补搜状态": "未补搜",
                "官网": "",
                "行业": "",
                "邮箱格式": "",
                "决策人": "",
                "LinkedIn": "",
                "进口记录": "",
                "电话": lead.get("phone", "") or "",
                "页面类型": page_type or "unknown",
                "买家类型": buyer_type or "unknown",
                "市场优先级": _get_market_priority(lead.get("country", "")),
            }
            _ex_local = _local_exclude_reason(lead)
            if _ex_local:
                fields["系统排除"] = _ex_local
            try:
                resp = _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records", {"fields": fields})
                record_id = resp.get("data", {}).get("record", {}).get("record_id", "")
                lead["_record_id"] = record_id
                leads_with_record_ids.append(lead)
                written += 1
            except Exception as we:
                print(f"[scheduler] 写入线索失败: {we}")
        _invalidate_leads_cache()
        judge_records = [
            {
                "record_id": lead.get("_record_id"),
                "官网": lead.get("website") or "",
                "联系邮箱": "",
                "公司/机构": lead.get("company_name") or "",
            }
            for lead in leads_with_record_ids if lead.get("_record_id")
        ]
        _start_judge_background(judge_records)
        print(f"[scheduler] 定时搜索完成，新增 {written}/{len(new_leads)} 条线索，判型已启动 {len(judge_records)} 条")
    except Exception as e:
        print(f"[scheduler] 定时搜索异常: {e}")
    finally:
        _finish_search_task_log(
            raw_leads, new_leads, leads_with_record_ids, dedup_done, domain_dropped)


async def _scheduled_inbox_cleanup():
    """每天清理一次满 15 天的无关邮件。客户邮件和内部邮件保留。"""
    try:
        from app import business
        deleted = business.cleanup_expired_unrelated_mails()
        print(f"[inbox] 每日清理无关邮件 {deleted} 封")
    except Exception as e:
        print(f"[inbox] 每日清理失败: {e}")


@app.on_event("startup")
async def startup_scheduler():
    """启动APScheduler定时任务"""
    try:
        from apscheduler.schedulers.asyncio import AsyncIOScheduler
        from apscheduler.triggers.cron import CronTrigger
        scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
        # 定时任务始终挂上。到点再读系统配置 ENABLE_SCHEDULED_SEARCH（优先于环境变量），
        # 关闭时直接返回。这样配置中心保存后不用重启。
        scheduler.add_job(_scheduled_leads_search, CronTrigger(hour=3, minute=0), id="leads_search_3am")
        scheduler.add_job(_scheduled_inbox_cleanup, CronTrigger(hour=3, minute=20), id="inbox_cleanup_daily")
        scheduler.start()
        print("[scheduler] APScheduler 已启动，定时主动搜索挂在每天 03:00；是否执行看系统配置 ENABLE_SCHEDULED_SEARCH")
    except Exception as e:
        print(f"[scheduler] APScheduler 启动失败: {e}")
    # 评分已停用，启动时不再跑 _migrate_legacy_scores()
    # 启动后复位因部署被杀掉而卡在"补搜中"的线索（幂等）
    try:
        asyncio.create_task(_reset_stuck_enrichment())
    except Exception as e:
        print(f"[enrich-reset] 复位任务启动失败: {e}")


# 启动时后台预热飞书「系统账号」表（建表+种子数据），不阻塞服务启动
threading.Thread(target=_warmup_account_table, daemon=True).start()
# 启动时后台预热飞书「商机线索」表（自动建表），不阻塞服务启动
threading.Thread(target=_warmup_leads_table, daemon=True).start()
# 启动时后台预热飞书「消息通知」表（自动建表），不阻塞服务启动
threading.Thread(target=_warmup_messages_table, daemon=True).start()
# 启动时后台预热飞书「开发信记录」表（自动建表），不阻塞服务启动
threading.Thread(target=_warmup_emails_table, daemon=True).start()


def _warmup_master_data():
    """启动后台预热主数据三表：建表 + 种子 + 运行时市场常量同步。"""
    try:
        from app import master_data as md
        md.init(_feishu_api, _ensure_named_table, FEISHU_ATK)
        md.load_all(force=True)
        codes, labels = md.refresh_market_runtime()
        print(f"[master-data] 主数据表就绪，启用市场: {','.join(codes or [])}")
    except Exception as e:
        print(f"[master-data] 预热失败（读取时将降级兜底）: {e}")


threading.Thread(target=_warmup_master_data, daemon=True).start()




@app.post("/api/admin/cleanup-all-leads")
async def api_cleanup_all_leads(request: Request):
    """清理线索：备份 + 删除。需登录 + admin 角色。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info:
        return JSONResponse({"ok": False, "message": "未登录"}, status_code=401)
    if canonical_role(user_info.get("role")) not in MANAGER_ROLES:
        return JSONResponse({"ok": False, "message": "仅管理员可操作"}, status_code=403)
    try:
        body = await request.json()
    except Exception:
        body = {}
    action = (body or {}).get("action", "scan")  # scan=预览, delete=删除
    
    tid = _ensure_leads_table()
    
    # 拉取全量线索
    all_records = []
    page_token = ""
    while True:
        path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records?page_size=100"
        if page_token:
            path += f"&page_token={page_token}"
        try:
            resp = _feishu_api("GET", path)
            items = resp.get("data", {}).get("items", [])
            all_records.extend(items)
            has_more = resp.get("data", {}).get("has_more", False)
            page_token = resp.get("data", {}).get("page_token", "")
            if not has_more:
                break
        except Exception as e:
            return JSONResponse({"ok": False, "message": f"拉取失败：{e}"}, status_code=500)
    
    if action == "scan":
        return {"ok": True, "action": "scan", "total": len(all_records), "preview": all_records[:5]}
    
    if action == "delete":
        # 备份到本地
        from datetime import datetime, timezone, timedelta
        timestamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d_%H%M%S")
        backup_file = f"RHC 运维备份/线索全量备份_{timestamp}.json"
        os.makedirs("RHC 运维备份", exist_ok=True)
        with open(backup_file, "w", encoding="utf-8") as f:
            json.dump({"timestamp": timestamp, "total": len(all_records), "records": all_records}, f, ensure_ascii=False, indent=2)
        
        # 批量删除线索
        record_ids = [r["record_id"] for r in all_records if "record_id" in r]
        deleted = 0
        for i in range(0, len(record_ids), 500):
            batch = record_ids[i:i+500]
            try:
                _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{tid}/records/batch_delete", {"records": batch})
                deleted += len(batch)
            except Exception as e:
                return JSONResponse({"ok": False, "message": f"删除线索失败：{e}", "deleted": deleted}, status_code=500)
        
        # 清除线索缓存
        _invalidate_leads_cache()
        
        # 同时清理消息通知表
        msg_deleted = 0
        try:
            msg_tid = _ensure_messages_table()
            msg_records = []
            page_token = ""
            while True:
                path = f"/bitable/v1/apps/{FEISHU_ATK}/tables/{msg_tid}/records?page_size=100"
                if page_token:
                    path += f"&page_token={page_token}"
                resp = _feishu_api("GET", path)
                items = resp.get("data", {}).get("items", [])
                msg_records.extend(items)
                if not resp.get("data", {}).get("has_more"):
                    break
                page_token = resp.get("data", {}).get("page_token", "")
            
            msg_ids = [r["record_id"] for r in msg_records if "record_id" in r]
            for i in range(0, len(msg_ids), 500):
                batch = msg_ids[i:i+500]
                _feishu_api("POST", f"/bitable/v1/apps/{FEISHU_ATK}/tables/{msg_tid}/records/batch_delete", {"records": batch})
                msg_deleted += len(batch)
        except Exception as e:
            # 消息清理失败不影响线索删除结果
            pass
        _invalidate_messages_cache()
        
        return {"ok": True, "action": "delete", "deleted": deleted, "messages_deleted": msg_deleted, "backup": backup_file}
    
    return JSONResponse({"ok": False, "message": "未知 action"}, status_code=400)



class BatchExclusionRequest(BaseModel):
    items: list  # [{"rid": "recxxx", "reason": "junk:low_score"}, ...]

class BatchRegionRequest(BaseModel):
    items: list  # [{"rid": "recxxx", "region": "非洲 - South Africa"}, ...]

@app.get("/favicon.ico", include_in_schema=False)
async def _favicon():
    """避免浏览器请求 /favicon.ico 时返回 404 JSON 报错。"""
    from fastapi.responses import Response
    return Response(status_code=204)


@app.post("/api/admin/batch-exclusion")
async def api_batch_exclusion(req: BatchExclusionRequest, request: Request):
    """批量写入系统排除字段（用于公海池规则打标）。未登录 401，非 admin 403。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    denied = _require_admin_user(user_info)
    if denied:
        return denied
    updated, errors = 0, 0
    for item in req.items:
        rid = item.get("rid", "")
        reason = item.get("reason", "")
        if not rid or not reason:
            continue
        try:
            _update_leads_record(rid, {"系统排除": reason})
            updated += 1
        except Exception as e:
            errors += 1
            print(f"[batch-exclusion] 更新失败 {rid}: {e}")
        import time; time.sleep(0.1)  # 限流
    _invalidate_leads_cache()
    return {"ok": True, "updated": updated, "errors": errors, "total": len(req.items)}


@app.post("/api/admin/backfill-market-priority")
async def api_backfill_market_priority(request: Request):
    """批量回填所有线索的市场优先级字段（P0/P1/P2），基于地区字段中的国家名计算。未登录 401，非 admin 403。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    denied = _require_admin_user(user_info)
    if denied:
        return denied
    leads = _fetch_leads(force_refresh=True)
    updated, skipped, errors = 0, 0, 0
    for ld in leads:
        rid = ld.get("record_id") or ld.get("_record_id") or ""
        if not rid:
            skipped += 1
            continue
        region = (ld.get("地区") or "").strip()
        current_mp = (ld.get("市场优先级") or "").strip()
        want_mp = _get_market_priority(region)
        if current_mp == want_mp:
            skipped += 1
            continue
        try:
            _update_leads_record(rid, {"市场优先级": want_mp})
            updated += 1
        except Exception as e:
            errors += 1
            print(f"[backfill-market-priority] 更新失败 {rid}: {e}")
        import time; time.sleep(0.1)  # 限流
    _invalidate_leads_cache()
    return {"ok": True, "updated": updated, "skipped": skipped, "errors": errors, "total": len(leads)}


@app.post("/api/admin/leads/batch-rescore")
async def api_admin_batch_rescore(request: Request):
    """已停用。Coze 打分不再调用，本接口直接返回。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    if not user_info or canonical_role(user_info.get("role")) not in MANAGER_ROLES:
        return JSONResponse({"ok": False, "message": "需要管理员权限"}, status_code=403)
    return {"ok": False, "message": "Coze 打分已停用，不再批量重算综合评分"}
    body = {}
    try:
        body = await request.json()
    except Exception:
        body = {}
    apply = bool(body.get("apply", False))
    target_ids = body.get("record_ids", None)  # None = 全部

    leads = _fetch_leads(force_refresh=True)
    if target_ids:
        leads = [ld for ld in leads if (ld.get("record_id") or ld.get("_record_id", "")) in target_ids]

    updated, skipped, errors, details = 0, 0, 0, []
    for ld in leads:
        rid = ld.get("record_id") or ld.get("_record_id") or ""
        if not rid:
            skipped += 1
            continue
        try:
            score, page_type, buyer_type = await call_coze_scoring_workflow(ld)
            old_score = ld.get("综合评分", 0) or 0
            old_pt = ld.get("页面类型", "") or ""
            old_bt = ld.get("买家类型", "") or ""
            grade = _grade_from_score(score)
            changes = []
            if score != old_score:
                changes.append(f"评分 {old_score}→{score}")
            if page_type and page_type != old_pt:
                changes.append(f"页面类型 {old_pt}→{page_type}")
            if buyer_type and buyer_type != old_bt:
                changes.append(f"买家类型 {old_bt}→{buyer_type}")

            if apply and changes:
                update_fields = {"综合评分": score, "评级": grade}
                if page_type:
                    update_fields["页面类型"] = page_type
                if buyer_type:
                    update_fields["买家类型"] = buyer_type
                _update_leads_record(rid, update_fields)
                updated += 1
                details.append({"record_id": rid, "company": ld.get("公司/机构", ""), "changes": changes})
            elif changes:
                details.append({"record_id": rid, "company": ld.get("公司/机构", ""), "changes": changes, "dry_run": True})
                skipped += 1
            else:
                skipped += 1
        except Exception as e:
            errors += 1
            details.append({"record_id": rid, "company": ld.get("公司/机构", ""), "error": str(e)})
            print(f"[batch-rescore] 打分失败 {rid}: {e}")
        import time; time.sleep(1)  # Coze API限流

    if apply:
        _invalidate_leads_cache()
    return {
        "ok": True,
        "apply": apply,
        "total": len(leads),
        "updated": updated,
        "skipped": skipped,
        "errors": errors,
        "details": details[:50],  # 最多返回50条明细
    }


@app.post("/api/admin/batch-region")
async def api_batch_region(req: BatchRegionRequest, request: Request):
    """批量更新线索地区字段（用于修复TLD映射缺失）。未登录 401，非 admin 403。"""
    token = _get_token_from_request(request)
    user_info = _verify_token(token) if token else None
    denied = _require_admin_user(user_info)
    if denied:
        return denied
    updated, errors = 0, 0
    for item in req.items:
        rid = item.get("rid", "")
        region = item.get("region", "")
        if not rid or not region:
            continue
        try:
            _update_leads_record(rid, {"地区": region})
            updated += 1
        except Exception as e:
            errors += 1
            print(f"[batch-region] 更新失败 {rid}: {e}")
        import time; time.sleep(0.1)  # 限流
    _invalidate_leads_cache()
    return {"ok": True, "updated": updated, "errors": errors, "total": len(req.items)}


@app.get("/api/judge/config")
async def api_judge_config_get(request: Request):
    """商机判型配置读取。需登录，只读。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    try:
        from app import business
        cfg = business.fetch_judge_config()
        return {"ok": True, "config": cfg}
    except Exception as e:
        print(f"[judge-config] 读取失败: {e}")
        return JSONResponse({"ok": False, "message": f"判型配置读取失败：{e}"}, status_code=502)


@app.get("/api/judge/market-config")
async def api_judge_market_config(request: Request, market: str = ""):
    """按市场查看正在使用的搜索词、判型词和域名。只读，不写飞书。"""
    _user_info, err = _business_auth(request)
    if err:
        return err
    try:
        from app.judge.markets import UnknownMarketError, market_config_view
        view = market_config_view(None if not str(market or "").strip() else market)
    except UnknownMarketError as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)
    except Exception as e:
        print(f"[judge-config] 市场配置读取失败: {e}")
        return JSONResponse({"ok": False, "message": f"市场配置读取失败：{e}"}, status_code=502)
    return {
        "ok": True,
        "market": view["code"],
        "name": view["name"],
        "markets": view["markets"],
        "config": {
            "搜索词表": view["search_terms"],
            "判型词表": view["keywords"],
            "域名名单": view["domains"],
        },
    }


class JudgeConfigWriteRequest(BaseModel):
    fields: Dict[str, Any] = {}


def _judge_write_error(exc: ValueError):
    """记录不存在是 404，其余 ValueError（重复、表不存在、字段不合法）是 400。"""
    msg = str(exc)
    status = 404 if msg == "记录不存在" else 400
    return JSONResponse({"ok": False, "detail": msg}, status_code=status)


@app.post("/api/judge/config/{table_key}")
async def api_judge_config_create(table_key: str, req: JudgeConfigWriteRequest, request: Request):
    """新增一条判型配置。需登录。主键重复 400。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    denied = _require_role(user_info, MANAGER_ROLES, "仅管理员可修改判型配置")
    if denied:
        return denied
    try:
        from app import business
        record_id = business.create_judge_record(table_key, req.fields or {})
        return {"ok": True, "record_id": record_id}
    except ValueError as e:
        return _judge_write_error(e)
    except Exception as e:
        print(f"[judge-config] 新增失败: {e}")
        return JSONResponse({"ok": False, "detail": f"新增失败：{e}"}, status_code=502)


@app.put("/api/judge/config/{table_key}/{record_id}")
async def api_judge_config_update(table_key: str, record_id: str,
                                  req: JudgeConfigWriteRequest, request: Request):
    """修改一条判型配置。需登录。记录不存在 404。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    denied = _require_role(user_info, MANAGER_ROLES, "仅管理员可修改判型配置")
    if denied:
        return denied
    try:
        from app import business
        business.update_judge_record(table_key, record_id, req.fields or {})
        return {"ok": True}
    except ValueError as e:
        return _judge_write_error(e)
    except Exception as e:
        print(f"[judge-config] 修改失败: {e}")
        return JSONResponse({"ok": False, "detail": f"修改失败：{e}"}, status_code=502)


@app.delete("/api/judge/config/{table_key}/{record_id}")
async def api_judge_config_delete(table_key: str, record_id: str, request: Request):
    """删除一条判型配置。需登录。记录不存在 404。"""
    user_info, err = _business_auth(request)
    if err:
        return err
    denied = _require_role(user_info, MANAGER_ROLES, "仅管理员可修改判型配置")
    if denied:
        return denied
    try:
        from app import business
        business.delete_judge_record(table_key, record_id)
        return {"ok": True}
    except ValueError as e:
        return _judge_write_error(e)
    except Exception as e:
        print(f"[judge-config] 删除失败: {e}")
        return JSONResponse({"ok": False, "detail": f"删除失败：{e}"}, status_code=502)


# ---------- 判型试跑 ----------

_JUDGE_SNAPSHOT = None
_JUDGE_LAST_RUN = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               'judge', 'last_run.json')


def _load_judge_snapshot():
    global _JUDGE_SNAPSHOT
    if _JUDGE_SNAPSHOT is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            'judge', 'pages_v30.json')
        _JUDGE_SNAPSHOT = json.load(open(path, encoding='utf-8'))
    return _JUDGE_SNAPSHOT


@app.get("/api/judge/preview/status")
def judge_preview_status():
    """看上次试跑是什么时候，有多少家"""
    if not os.path.exists(_JUDGE_LAST_RUN):
        return {"has_baseline": False}
    data = json.load(open(_JUDGE_LAST_RUN, encoding='utf-8'))
    return {
        "has_baseline": True,
        "run_at": data.get("run_at"),
        "total": data.get("total"),
        "verdicts": data.get("verdicts"),
    }


@app.post("/api/judge/preview")
def judge_preview():
    """用当前飞书配置跑全量，跟上次结果对比"""
    from app.judge.judge_v30 import Judge
    from app.judge.config_builder import build_market_config

    market = build_market_config()
    j = Judge(market=market)
    snapshot = _load_judge_snapshot()

    results = []
    verdict_count = {"直接相关": 0, "待确认": 0, "不相关": 0}
    for rec in snapshot:
        r = j.judge(rec)
        results.append({
            "domain": r["domain"],
            "verdict": r["verdict"],
            "role": r["role"],
            "evidence": r["evidence"],
        })
        if r["verdict"] in verdict_count:
            verdict_count[r["verdict"]] += 1

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    changes = []
    has_baseline = os.path.exists(_JUDGE_LAST_RUN)
    if has_baseline:
        last = json.load(open(_JUDGE_LAST_RUN, encoding="utf-8"))
        last_map = {x["domain"]: x for x in last.get("results", [])}
        for r in results:
            old = last_map.get(r["domain"])
            if old and old["verdict"] != r["verdict"]:
                changes.append({
                    "domain": r["domain"],
                    "before": old["verdict"],
                    "after": r["verdict"],
                    "role": r["role"],
                    "evidence": r["evidence"],
                })

    json.dump({
        "run_at": now,
        "total": len(results),
        "verdicts": verdict_count,
        "results": results,
    }, open(_JUDGE_LAST_RUN, "w", encoding="utf-8"), ensure_ascii=False)

    return {
        "run_at": now,
        "total": len(results),
        "verdicts": verdict_count,
        "has_baseline": has_baseline,
        "changed": len(changes),
        "changes": changes,
    }


# Serve frontend - 按确定性优先级选择第一个存在的目录（仓库根 frontend 为权威版本）
_candidate_dirs = [
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "frontend"),  # <repo>/frontend（权威，优先）
    os.path.join(os.path.dirname(__file__), "frontend"),                                 # /app/frontend
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "frontend"),                # /backend/frontend（旧副本，兜底）
]
static_dir = None
for _d in _candidate_dirs:
    if os.path.isdir(_d):
        static_dir = _d
        break
# Serve generated uploads (transparent PNGs etc.) as static files
_uploads_dir = os.path.join(os.path.dirname(os.path.dirname(__file__)), "uploads")
os.makedirs(_uploads_dir, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=_uploads_dir), name="uploads")

if static_dir:
    app.mount("/", StaticFiles(directory=static_dir, html=True), name="frontend")



if __name__ == "__main__":
    port = int(os.getenv("PORT", 8000))
    uvicorn.run(app, host="0.0.0.0", port=port)
