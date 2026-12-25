#!/usr/bin/env python3
"""Telegram -> Cursor bridge: one Telegram chat drives one machine's Cursor session.

Messages are pasted into an existing tmux session named `cursor` when that
session is alive. If it is gone, one `cursor-agent -p` process runs instead.
The finished answer is sent back through the Telegram Bot API.
"""
from __future__ import annotations

import fcntl
import datetime
import http.client
import hashlib
import importlib.util
import json
import mimetypes
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path

HOME = os.path.expanduser("~")
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)
import bridge_flow_progress as _flow_progress  # noqa: E402
from bridge_public_text import strip_display_emoji, strip_memory_citation  # noqa: E402
from bridge_i18n import Language  # noqa: E402
import terminal_turn_mirror as _turn_mirror  # noqa: E402


def env(k, default=None):
    v = os.environ.get(k)
    return v if v not in (None, "") else default


def int_env(k, default, minimum=1):
    try:
        v = int(env(k, str(default)))
    except (TypeError, ValueError):
        return default
    return v if v >= minimum else default


def bool_env(k, default=False):
    v = env(k)
    if v is None:
        return default
    return str(v).strip().lower() in {"1", "true", "yes", "y", "on"}


def float_env(k, default):
    try:
        v = float(env(k, str(default)))
    except (TypeError, ValueError):
        return default
    return v if v > 0 else default


TOKEN_FILE = env("CUB_TOKEN_FILE")
# No default on purpose: a shipped chat id would hand strangers this machine.
CHAT_ID = env("CUB_CHAT_ID", "") or ""
STATE_DIR = env("CUB_STATE_DIR", os.path.join(HOME, ".cursor-telegram-bridge", "state"))
LANGUAGE = Language(Path(STATE_DIR).expanduser(), default="en", env_prefix="CUB", state_name="cursor-bridge-language.json")


def tr(source, **values):
    return LANGUAGE.text(source, **values)


def consume_language_command(text):
    reply = LANGUAGE.command(text or "")
    if reply is None:
        return False
    deliver_mesh_event("report", reply)
    return True


NAME = env("CUB_NAME", "cursor")
NODE_KEY = env("CUB_NODE_KEY", NAME)
DRY_RUN = bool_env("CUB_DRY_RUN", False)
TMUX_SOCKET = env("CUB_TMUX_SOCKET", "default")
TMUX_SESSION = env("CUB_TMUX_SESSION", "cursor")
TMUX_PANE = env("CUB_TMUX_PANE", f"{TMUX_SESSION}:0.0")
TUI_SUBMIT_KEY = env("CUB_TUI_SUBMIT_KEY", "Enter")
TUI_SUBMIT_DELAY = float_env("CUB_TUI_SUBMIT_DELAY", 0.3)
TUI_SUBMIT_CONFIRM = bool_env("CUB_TUI_SUBMIT_CONFIRM", True)
try:
    TUI_SUBMIT_CONFIRM_WAIT = float(env("CUB_TUI_SUBMIT_CONFIRM_WAIT", "1.5"))
except (TypeError, ValueError):
    TUI_SUBMIT_CONFIRM_WAIT = 1.5
if TUI_SUBMIT_CONFIRM_WAIT < 0:
    TUI_SUBMIT_CONFIRM_WAIT = 1.5
TUI_SUBMIT_RETRY = int_env("CUB_TUI_SUBMIT_RETRY", 1, minimum=0)
# 0 이면 추가 대기 없음. float_env 는 0 을 기본값으로 되돌리므로 여기서 직접 읽는다.
# T-261007-021: /clear 직후 짧은 질문은 입력칸에 남아 보여도 일기장이 몇 초 늦게 생긴다.
try:
    TUI_LATE_SUBMIT_GRACE = float(env("CUB_TUI_LATE_SUBMIT_GRACE", "5"))
except (TypeError, ValueError):
    TUI_LATE_SUBMIT_GRACE = 5.0
if TUI_LATE_SUBMIT_GRACE < 0:
    TUI_LATE_SUBMIT_GRACE = 5.0
# T-261225-086: 0 이면 붙이기 앞과 첫 제출키 앞에서 창·입력칸을 확인하지 않는다. 커서가 입력칸 모양을 바꿔
# 확인이 늘 실패할 때 쓰는 비상 스위치다.
SUBMIT_SCREEN_GUARD = bool_env("CUB_SUBMIT_SCREEN_GUARD", True)
TUI_POLL_INTERVAL = float_env("CUB_TUI_POLL_INTERVAL", 0.5)
TUI_PASTE_RESOLVE_SEC = float_env("CUB_TUI_PASTE_RESOLVE_SEC", 3.0)
# paste 토큰이 옛 일기장 마지막 user 와 같아도, job 시작 전 mtime 은 후보에서 뺀다.
TRANSCRIPT_PICK_MTIME_SLACK_SEC = float_env("CUB_TRANSCRIPT_PICK_MTIME_SLACK_SEC", 5.0)
TUI_IDLE_SEC = float_env("CUB_TUI_IDLE_SEC", 8.0)
TUI_WAIT_SEC = int_env("CUB_TUI_WAIT_SEC", 900, minimum=10)
# 턴이 아직 도는 중(도구 호출·일기장 성장)이면 TUI_WAIT_SEC 를 넘겨도 기다린다 — 하드캡.
# 2026-09-04 23:33 live fire: 24분짜리 턴이 15분 캡에 걸려 헤드리스 cursor-agent 가
# 같은 프롬프트를 다시 돌렸다(중복 작업자) + 진짜 답은 폰에 안 갔다.
TUI_WAIT_MAX_SEC = int_env("CUB_TUI_WAIT_MAX_SEC", 7200, minimum=10)
# 연장 중 일기장이 이 시간 동안 한 줄도 안 자라면 멈춘 턴으로 보고 포기한다.
TUI_BUSY_STALL_SEC = int_env("CUB_TUI_BUSY_STALL_SEC", 900, minimum=30)
TUI_BUSY_INJECT = bool_env("CUB_BUSY_INJECT", True)
TUI_FALLBACK_HEADLESS = bool_env("CUB_TUI_FALLBACK_HEADLESS", True)
TUI_MIRROR_LOCAL = bool_env("CUB_TUI_MIRROR_LOCAL", False)
TUI_MIRROR_LOCAL_INTERVAL = float_env("CUB_TUI_MIRROR_LOCAL_INTERVAL", 5.0)
TUI_MIRROR_LOCAL_PROMPT_MAX = int_env("CUB_TUI_MIRROR_LOCAL_PROMPT_MAX", 2500, minimum=20)
# T-260906-011: idle 컨텍스트 가드. 상태줄 % 만 읽고 /context 주입은 하지 않는다.
# PCT=0 이면 끔. 쿨다운 기본 600초. awaiting-human 은 세우지 않는다.
CUB_CONTEXT_CLEAR_PCT = int_env("CUB_CONTEXT_CLEAR_PCT", 50, minimum=0)
CUB_CONTEXT_CLEAR_COOLDOWN_SEC = int_env("CUB_CONTEXT_CLEAR_COOLDOWN_SEC", 600, minimum=0)
_CONTEXT_GUARD_LAST_AT = 0.0
CURSOR_BIN = env("CUB_CURSOR_BIN", "cursor-agent")
TRANSCRIPT_ROOT = env(
    "CUB_TRANSCRIPT_ROOT",
    os.path.join(HOME, ".cursor", "projects"),
)
LOG_KEY = "cub_tui_lane"
TUI_CLEAR_CONFIRM = "세션을 비웠습니다. 이어서 말씀하시면 됩니다."
TUI_RESET_TOKENS = frozenset({"/clear", "/new"})
TUI_NATIVE_SLASH_TOKENS = TUI_RESET_TOKENS | frozenset({"/context"})
TUI_CONTEXT_PERCENT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%(?:\s*·|\s|$)")
TUI_CONTEXT_STATUS_RE = re.compile(
    r"(?:Composer|Auto|Fast|GPT)[^\n%]*?(\d+(?:\.\d+)?)\s*%",
    re.IGNORECASE,
)
TUI_CONTEXT_TOKENS_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*[Kk]\s*/\s*(\d+(?:\.\d+)?)\s*[Kk]\b"
)
TUI_CONTEXT_USED_RE = re.compile(
    r"(?:^|\b)(?:used|사용)\b[^\n%]*?(\d+(?:\.\d+)?)\s*%",
    re.IGNORECASE,
)
DOWNLOAD_ATTEMPT_TIMEOUT = int_env("CUB_DOWNLOAD_TIMEOUT", 30, minimum=5)
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
# T-260921-022 — 코덱스 T-260921-018·그록 T-260921-019 와 같이 추천 버블·확인 버튼은 기본 off.
#   켜려면 CUB_SUGGESTED_REPLY_SPLIT=1. 꺼진 동안에는 꼬리 태그도 본문에 남기지 않는다.
SUGGESTED_REPLY_SPLIT = bool_env("CUB_SUGGESTED_REPLY_SPLIT", False)
CUB_FLOW_MIRROR_ENV = "CUB_FLOW_MIRROR"
CUB_FLOW_MIRROR_FLAG = os.path.join(STATE_DIR, "cursor-bridge-flow-mirror.on")
CUB_FLOW_MIRROR_DETAIL_ENV = "CUB_FLOW_MIRROR_DETAIL"
CUB_FLOW_MIRROR_DETAIL_FLAG = os.path.join(STATE_DIR, "cursor-bridge-flow-mirror-detail.on")
SUGGESTED_CALLBACK_PREFIX = "cub-sr"
SUGGESTED_BUTTON_TEXT = "확인"
SUGGESTED_SENT_BUTTON_TEXT = "✅ 보냄"
SUGGESTED_DONE_CALLBACK = f"{SUGGESTED_CALLBACK_PREFIX}:done"
SUGGESTED_STORE_MAX = 40
SUGGESTED_SURFACE = "direct"
SUGGESTED_SPLIT_LOG_KEY = "cub_suggested_split"
APPROVAL_CALLBACK_PREFIX = "cub-approval"
APPROVAL_BUTTON_TEXT = "▶ Run Everything"
APPROVAL_DONE_BUTTON_TEXT = "✅ Run Everything"
APPROVAL_DONE_CALLBACK = f"{APPROVAL_CALLBACK_PREFIX}:done"
APPROVAL_SURFACE_ENABLED = bool_env("CUB_APPROVAL_SURFACE", True)
APPROVAL_POLL_INTERVAL = float_env("CUB_APPROVAL_POLL_INTERVAL", 1.0)
# Letter-key TUI menus (MCP Approve all / Continue without / Quit, Aside).
# Distinct from tool-approval Run Everything (cub-approval) and /model picker.
CHOICE_CALLBACK_PREFIX = "cub-choice"
CHOICE_DONE_CALLBACK = f"{CHOICE_CALLBACK_PREFIX}:done"
CHOICE_SURFACE_ENABLED = bool_env("CUB_CHOICE_SURFACE", True)
# T-261107-009 (코덱스 T-261107-007 과 같은 계약): 사용자의 답을 기다리는 카드(승인·선택·ACP 권한)의
# 원본 메시지를 소유자 개인 대화에서 조용히 고정하고, 답·닫힘·만료 때 그 카드만 해제한다.
QUESTION_PIN_TTL = 3600
QUESTION_PIN_MAX_ATTEMPTS = 3
QUESTION_PIN_RETRY_SEC = 60.0
# /clear after Ctrl+C + --resume: lsof can miss store.db for a couple seconds.
RESET_IDENTITY_RETRY_SEC = float_env("CUB_RESET_IDENTITY_RETRY_SEC", 2.5)
RESET_IDENTITY_RETRY_INTERVAL = float_env("CUB_RESET_IDENTITY_RETRY_INTERVAL", 0.4)
RESET_IDENTITY_UNKNOWN_MSG = (
    "/clear 보류: Cursor 세션을 식별하지 못했습니다. 커서 창을 확인하거나 브릿지를 재시작한 뒤 다시 보내 주세요."
)
RESET_IDENTITY_EMPTY_STORE_MSG = (
    "/clear 보류: 화면은 비어 있지 않은데 열린 Cursor 채팅 store 가 없습니다. "
    "커서 창을 확인하거나 브릿지를 재시작한 뒤 다시 보내 주세요."
)
# /model — clb 의 MODEL_CALLBACK 메뉴 동형. Cursor 는 TUI 모델 피커(/model → 필터 → Enter)로만
# 바꿀 수 있어, 폰에서 고르면 그 키 시퀀스를 대신 친다 (2026-09-04 20:1x 실측).
MODEL_CALLBACK_PREFIX = "cub-model"
MODEL_CLOSE_CALLBACK = f"{MODEL_CALLBACK_PREFIX}:close"
MODEL_PAGE_CALLBACK = f"{MODEL_CALLBACK_PREFIX}:page"
# T-261116-006: 버튼 목록은 Cursor CLI 의 실제 목록(`cursor-agent models`)에서 만든다. 새 모델이
# 나오면 코드 수정 없이 메뉴에 뜬다. 우선순위 = CUB_MODEL_MENU(명시) > 실측 목록(캐시) > 아래 고정 목록.
# 고정 목록은 실측·캐시가 모두 없을 때만 쓴다(2026-11-16 실측 기준, 목록에서 빠진 Gemini 3.7 Flash 제외).
MODEL_MENU_STATIC = (
    "Claude Opus 5.5", "Claude Fable 5.2", "Claude Fable 5.1", "Claude Opus 5", "GPT-5.6 Sol", "GPT-5.5",
    "Composer 2.5", "Claude Fable 5", "Claude Opus 4.8", "Grok 4.6", "Grok 4.5", "Gemini 3.8 Flash",
)
_MODEL_MENU_ENV = tuple(m.strip() for m in (env("CUB_MODEL_MENU") or "").split(",") if m.strip())
MODEL_MENU_OVERRIDE = bool(_MODEL_MENU_ENV)
MODEL_MENU = _MODEL_MENU_ENV or MODEL_MENU_STATIC
# 실측 목록 캐시 수명. 지나면 다음 /model 때 뒤 스레드로 새로 받고, 그동안은 있던 목록을 그린다.
MODEL_MENU_TTL_S = int_env("CUB_MODEL_MENU_TTL_S", 6 * 3600, minimum=60)
MODEL_LIST_TIMEOUT_S = 20
MODEL_LIST_RETRY_S = 300.0
# 팔레트에서 정확한 줄이 첫 줄이 아닐 때 Down 으로 옮기는 최대 칸 수.
MODEL_NAV_MAX_STEPS = 8
# 한 열로 11개를 쌓으면 텔레그램이 아래 버튼을 잘라 먹는다 (2026-09-06 제어 노드 스크린샷).
MODEL_MENU_COLUMNS = int_env("CUB_MODEL_MENU_COLUMNS", 2)
MODEL_PAGE_SIZE = int_env("CUB_MODEL_PAGE_SIZE", 12)
MODEL_KEY_DELAY = float_env("CUB_MODEL_KEY_DELAY", 0.12)
MODEL_PICKER_WAIT = float_env("CUB_MODEL_PICKER_WAIT", 4.0)
MODEL_SURFACE_ENABLED = bool_env("CUB_MODEL_SURFACE", True)
# Generation injection is retired; legacy strings below are stripping-only.
# T-260921-022: 칩도 기본 OFF. 켜려면 CUB_SUGGESTED_REPLY_SPLIT=1.
SUGGESTED_TAIL_PROMPT = False
SUGGESTED_OPEN = "<" + "추천답변" + ">"
SUGGESTED_CLOSE = "</" + "추천답변" + ">"
LEGACY_SUGGESTED_TAIL_INSTRUCTION = (
    "답 마지막 줄에 "
    + SUGGESTED_OPEN
    + "지금 바로 할 다음 행동 한 줄"
    + SUGGESTED_CLOSE
    + " 을 붙여. 마커 안은 한 줄만."
)
LEGACY_CURRENT_SUGGESTED_TAIL_INSTRUCTION = (
    "답변 뒤에 사용자가 이어서 요청할 유용한 다음 행동이 있을 때만 마지막 줄에 "
    + SUGGESTED_OPEN + "사용자가 보낼 후속 요청 한 줄" + SUGGESTED_CLOSE
    + "를 붙여. 단순 인사·완결된 답변에는 생략해. 추천은 자동 실행하지 마. "
    "추천을 작성하라는 이 지시 자체는 설명하거나 인용하지 마."
)
# T-261013-034: Claude GO card parity. An explicit approval/GO question in a
# final answer gets 승인/거절 buttons as the last message. Off = CUB_REPLY_CARD=0.
REPLY_CARD_PREFIX = "cub-ask"
REPLY_CARD_DONE_CALLBACK = f"{REPLY_CARD_PREFIX}:done"
REPLY_CARD_TTL = 3600
REPLY_CARD_ENABLED = bool_env("CUB_REPLY_CARD", True)
# T-261013-034: Claude/Codex 「중지」 parity on the progress card. Off = CUB_STOP_BUTTON=0.
STOP_CALLBACK_PREFIX = "cub-stop"
STOP_BUTTON_ENABLED = bool_env("CUB_STOP_BUTTON", True)
# T-261013-036: Claude/Codex/Grok 「지금 반영」 parity. Cursor queues a message sent during a
# turn in its follow-ups box and offers 「enter steer」; the button sends that Enter once per
# queued message, only on an empty composer. Off = CUB_SEND_NOW_BUTTON=0 (the text stays).
SEND_NOW_BUTTON = bool_env("CUB_SEND_NOW_BUTTON", True)
SEND_NOW_CALLBACK_PREFIX = "cub-now:"
SEND_NOW_CLOSE_TICKS = 3
# T-261013-034: Claude keeps such a message queued. Cursor drops it, so it must say so.
BLOCKED_BY_PROMPT_NOTICE = ("커서 화면에 승인 또는 선택 창이 떠 있어 방금 메시지를 넣지 못했습니다. "
                            "창을 처리한 뒤 같은 메시지를 다시 보내 주세요.")
# T-261225-086: 막힌 글이 대기열에 남아 있을 때의 안내다. 위 안내를 쓰면 사용자가 다시 보내 두 번 들어간다.
HELD_BY_PROMPT_NOTICE = {
    "ko": "커서가 창의 답을 기다리고 있습니다. 창에 먼저 답해 주세요. 방금 메시지는 창이 닫히면 넣겠습니다.",
    "en": "Cursor is waiting for an answer on its screen. Answer that first. "
          "Your message goes in once the screen closes.",
}
# sol-260901-0854 — 폰에는 사람용 모델 답 1~2줄만. TUI/세션 원문·마커 금지.
# 0 = 줄 수 제한 없음(Claude·Grok 브릿지와 동일 — 모델 발화 전문을 보낸다. 길이 분할은
# 발신 래퍼가 4096 단위로 한다). 2026-09-04 11:4x 「장난해?」— 진행 보고가 2줄에서
# 잘려 「오늘 진행 상황 정리입니다. **완료**」만 도착했다. 양수면 그 줄 수에서 자른다.
PHONE_FACING_MAX_LINES = int_env("CUB_PHONE_MAX_LINES", 0, minimum=0)
# 2026-09-04 23:16 live fire: Cursor 일기장이 최종답 텍스트 블록 *뒤에* 그 턴의 생각 요약
# (영문 1인칭 산문 4~7단락)을 이어 붙였다. 폰에 "I also want to add ops/…" 버블이 갔다.
# 답 본문이 한글인데 꼬리가 한글 0·1인칭 영문 산문 덩어리면 그 덩어리를 걷는다.
STRIP_TRAILING_REASONING = bool_env("CUB_STRIP_TRAILING_REASONING", True)
_REASONING_OPENER_RE = re.compile(
    r"^(?:I|I'm|I’m|I'll|I’ll|I've|I’ve|I'd|I’d|Now I|So I|My plan|Let me|The user)\b"
)
# 2026-09-05 19:34 live fire: 꼬리가 "The diff check didn't show anything conclusive, …
# so I can go ahead and answer the user." — 첫 단어가 1인칭이 아니라 위 opener 를 비껴갔다.
# 생각 요약은 어디선가 반드시 1인칭(I/me/my)이나 "the user" 를 쓴다. 덩어리 안 어디든 있으면 리즈닝.
_REASONING_FIRST_PERSON_RE = re.compile(
    r"\b(?:I|I'm|I’m|I'll|I’ll|I've|I’ve|I'd|I’d|me|my|the user)\b"
)
_HANGUL_RE = re.compile(r"[\uac00-\ud7a3]")
_PHONE_MARKER_RE = re.compile(r"\[REDACTED\]|\[sol-cycle[^\]]*\]", re.IGNORECASE)
# T-260901-045 (intern 18:02 macOS 노드 TG) — 운영 프로브 태그가 사람 답에 섞여 폰에 갔다:
#   「CYCLE-V-1800: 지금 … KST. LIVE-2102-V-1723: cub #2102 SHA pid q=0 TOAST-V-1652.」
# _PHONE_MARKER_RE 는 꼬리 추천답변 분리·복붙 버블 덤프 판정에도 쓰이므로 넓히지 않는다
# (거기에 \bpid\b·\bSHA\b 를 넣으면 `kill $pid` 코드 버블이 덤프로 버려진다).
# 대신 phone_facing_answer 의 산문 줄에서만, 대소문자 구분으로 좁게 건다.
#   강한 토큰 = 태그 모양 자체가 프로브인 것(CYCLE-V-1800, LIVE-2102-V-1723, TOAST-V-1652,
#              VERIFY-H-1, GO045-H-1917, TRACE-1537, ENTER-TRACE-0912, cub #2102).
#   약한 토큰 = 그 자체로는 일반 단어·값(SHA·pid·PID·TRACE·q=0). 강한 토큰과 공백으로
#              붙어 한 덩어리일 때만 함께 걷는다. 「SHA-256」「pid 파일」「stack trace」
#              「q=0 은 대기열이 비었다는 뜻」은 남는다.
_PHONE_PROBE_STRONG = (
    r"(?:CYCLE|LIVE|TOAST|VERIFY|ENTER-TRACE|TRACE)(?:-[A-Z0-9]+)+:?"
    r"|GO[0-9]*(?:-[A-Z0-9]+){2,}:?"
    r"|cub[ \t]*#[ \t]*[0-9]+"
)
_PHONE_PROBE_WEAK = r"SHA|PID|pid|TRACE|q=[0-9]+"
_PHONE_PROBE_TOKEN = rf"(?:{_PHONE_PROBE_STRONG}|{_PHONE_PROBE_WEAK})"
_PHONE_PROBE_CLUSTER_RE = re.compile(
    rf"(?<![A-Za-z0-9_#$/.\-]){_PHONE_PROBE_TOKEN}(?:[ \t]+{_PHONE_PROBE_TOKEN})*"
    r"(?![A-Za-z0-9_#$/\-])"
)
_PHONE_PROBE_STRONG_RE = re.compile(rf"(?:{_PHONE_PROBE_STRONG})")
_PHONE_DUMP_LINE_RE = re.compile(
    r"(?:^|\b)(?:CONFLICTING|DIRTY)\b|^\s*##\s+main\b|^\s*cub_tui_lane\b|^\s*grb_tui_lane\b",
    re.IGNORECASE,
)
# T-260902-009 — Agent 내부 thinking / skill / tool / status. 한 문구가 아니라 클래스.
_PHONE_AGENT_META_VERBS = (
    "considering|exploring|thinking|analyzing|planning|searching|"
    "investigating|reading|writing|running|using|invoking|checking|"
    "reviewing|looking|figuring|deciding|evaluating|inspecting"
)
_PHONE_AGENT_META_PREFIX_RE = re.compile(
    rf"(?ix)^(?:\*\*(?:{_PHONE_AGENT_META_VERBS})\b[^*]*\*\*\s*)+"
)
# T-260914-003 00:54 live: 한글 답 뒤 단독 문단 「I'm thinking...」이 폰에 갔다.
# thinking 동사는 줄 시작일 때만 잡히고, "I'm thinking" 은 그 앞이 I 라 비껴갔다.
# (?x) 블록이라 공백은 \s 로만 쓴다.
_PHONE_THINKING_LINE_RE = re.compile(
    r"(?ix)^i(?:['’]m|\s+am)\s+thinking\b"
)
_PHONE_AGENT_META_LINE_RE = re.compile(
    rf"(?ix)^(?:"
    rf"\*\*(?:{_PHONE_AGENT_META_VERBS})\b[^*]*\*\*"
    rf"|(?:considering|exploring|thinking|analyzing|planning)\s+\S+"
    rf"|i(?:['’]m|\s+am)\s+thinking\b"
    rf"|i\s+need\s+to\s+(?:figure|check|investigate|determine|look|see)\b"
    rf"|(?:using|invoking|running|calling)\s+(?:the\s+)?[\w./-]+\s+"
    rf"(?:skill|subagent|tool|function)\b"
    rf"|(?:skill|tool|status)\s*:"
    rf"|askquestion\b"
    rf")"
)
TELEGRAM_ORIGIN_PROMPTS_MAX = 32
# T-260914-021: 받은지시·터미널질문 카드 1회 미러 이력.
MIRRORED_PROMPT_MAX = 40
# T-260905-006 — 오케 배차 운반체는 사람이 터미널에 친 질문이 아니다.
# 미러가 첫 줄 `[claude-skills HEAD: …]` 를 「터미널에서 물어본 것」으로 폰에 에코하면
# 사용자가 「뭐냐이게」가 된다. 답은 보내고 라벨만 뺀다.
_DISPATCH_CARRIER_RE = re.compile(r"\[directive-carrier nonce:\s*carrier-\d+")
_DISPATCH_HEAD_RE = re.compile(
    r"^\[(?:claude-skills HEAD|CLAUDE-REVIEW-ROUTE|NODE-ACK-)",
    re.MULTILINE,
)
_DISPATCH_ROUTE_RE = re.compile(r"^from=\S+\s*\|?\s*task=", re.MULTILINE)
_DISPATCH_FLEET_RE = re.compile(r"\[APPROVED-FLEET(?:\s+task=|\])")

if not DRY_RUN:
    if not TOKEN_FILE or not os.path.isfile(TOKEN_FILE):
        sys.exit(f"❌ CUB_TOKEN_FILE 부재: {TOKEN_FILE}")
    with open(TOKEN_FILE, encoding="utf-8") as f:
        TOKEN = json.load(f).get("api_key", "").strip()
    if not TOKEN:
        sys.exit(f"❌ 토큰 비어있음: {TOKEN_FILE}")
else:
    TOKEN = ""

if not CHAT_ID:
    sys.exit(
        "CUB_CHAT_ID is not set. Set it to your own Telegram chat id - "
        "the bridge only answers that one chat. See README.md, Step 2."
    )

os.makedirs(STATE_DIR, exist_ok=True)
OFFSET_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.offset")
HEALTH_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.health.json")
INBOX_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.inbox.jsonl")
CURSOR_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.tui-cursor.json")
TUI_INFLIGHT_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.tui-inflight.json")
HEADLESS_TRANSCRIPTS_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.headless-transcripts.json")
SUGGESTED_STORE_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.suggested.json")
MODEL_STORE_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.model.json")
MODEL_LIST_CACHE_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.models-cache.json")
APPROVAL_STORE_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.approval.json")
CHOICE_STORE_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.choice.json")
QUESTION_PIN_STORE_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.question-pins.json")
REPLY_CARD_STORE_FILE = os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.reply-card.json")
API = f"https://api.telegram.org/bot{TOKEN}" if TOKEN else ""

JOBS: queue.Queue = queue.Queue()
_TUI_JOB_ACTIVE = threading.Event()
_TYPING_ACTIVE = threading.Event()
# 잡이 없는데도 커서 턴이 도는 중(로컬 타이핑 · busy 삽입 뒤 앞 턴 final 로 잡이 먼저 닫힘 ·
# 정체 15분 넘겨 wait 만 끝남). local mirror 가 일기장 꼬리를 읽을 때마다 갱신하고
# typing_loop 가 이걸 보고 「입력 중…」을 유지한다 (2026-09-06 00:2x 사용자 「진행하고있는데
# 입력중에 표시가안된다」).
_TUI_TURN_BUSY = threading.Event()
_COMPOSER_LOCK_HELD = threading.local()
_TUI_ADMISSION_LOCK = threading.RLock()
_HEALTH_LOCK = threading.Lock()
_HARVEST_GEN = 0
# T-261013-036: why each generation started. "followup" = a Telegram message queued
# behind a running turn (the turn keeps going), "stop" = a stop keyword, else "new".
_GEN_REASON = {}
_LAST_FINAL_BODY = ""
_LAST_FINAL_SCOPE = None
_LAST_FINAL_LOCK = threading.Lock()
_HARVEST_LOCK = threading.Lock()
_TUI_RESET = threading.Event()
_HEALTH = {
    "pid": os.getpid(),
    "name": NAME,
    "started_at": time.time(),
    "last_poll_at": 0.0,
    "last_poll_ok_at": 0.0,
    "poll_fail_streak": 0,
    "last_enqueue_at": 0.0,
    "last_job_started_at": 0.0,
    "last_job_done_at": 0.0,
    "enqueued": 0,
    "done": 0,
    "spool_errors": 0,
    "queue_depth": 0,
    "worker_alive": False,
}
_WORKER_THREAD = None
HEALTH_INTERVAL = int_env("CUB_HEALTH_INTERVAL", 30, minimum=5)


def _read(path):
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _write(path, val):
    Path(path).write_text(str(val), encoding="utf-8")


def health_snapshot():
    """grok-telegram-bridge health_snapshot 동형 — 큐 깊이·워커 생존·기록 시각 포함."""
    with _HEALTH_LOCK:
        snap = dict(_HEALTH)
    snap["queue_depth"] = JOBS.qsize()
    snap["worker_alive"] = bool(_WORKER_THREAD and _WORKER_THREAD.is_alive())
    snap["written_at"] = time.time()
    return snap


def health_write():
    """상태 파일 원자 갱신. 실패해도 브릿지는 죽지 않는다(fail-open).

    tmp 경로는 호출마다 유일해야 한다 — grb T-260822-028 실측: 고정 tmp 를
    ticker·poller·enqueue·worker 네 스레드가 공유하면 os.replace 가 서로를 밟아
    ENOENT 로 죽는다. 유일 tmp + os.replace 면 락 없이 충돌이 없다.
    """
    tmp = f"{HEALTH_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        snap = health_snapshot()
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(snap, fh, ensure_ascii=False)
        os.replace(tmp, HEALTH_FILE)
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} health write 실패: {exc}", file=sys.stderr)
        try:
            os.unlink(tmp)
        except Exception:  # noqa: BLE001
            pass


def health_mark(**fields):
    """카운터(enqueued/done/spool_errors)는 증분, 나머지는 대입 — grb 계약."""
    if fields:
        with _HEALTH_LOCK:
            for key, value in fields.items():
                if key in ("enqueued", "done", "spool_errors"):
                    _HEALTH[key] = _HEALTH.get(key, 0) + value
                else:
                    _HEALTH[key] = value
    health_write()


def health_ticker():
    """주기 하트비트. 적체가 있을 때만 로그로도 말한다(정상 시 침묵)."""
    while True:
        health_write()
        depth = JOBS.qsize()
        if depth > 0:
            snap = health_snapshot()
            idle = time.time() - (snap["last_job_done_at"] or snap["started_at"])
            print(
                f"{time.strftime('%m-%d %H:%M:%S')} "
                f"cursor-bridge[{NAME}] backlog queue_depth={depth} "
                f"enqueued={snap['enqueued']} done={snap['done']} "
                f"since_last_done={idle:.0f}s worker_alive={snap['worker_alive']}",
                flush=True,
            )
        time.sleep(HEALTH_INTERVAL)


def inbox_spool(update_id, source, text):
    """수신분을 offset 전진 전에 디스크에 남긴다. 실패는 health spool_errors 로 드러낸다."""
    rec = {
        "ts": time.time(),
        "update_id": update_id,
        "source": source,
        "text": text,
    }
    try:
        with open(INBOX_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except OSError as exc:
        print(f"{LOG_KEY} inbox spool 실패: {exc}", file=sys.stderr)
        health_mark(spool_errors=1)


# timeout 인자는 소켓 제한이다. getUpdates 롱폴 초는 long_poll_timeout 으로만 쿼리에 넣는다.
# 소켓 제한이 롱폴보다 짧으면 서버가 응답을 붙드는 동안 URLError 가 난다.
GETUPDATES_LONG_POLL_SEC = 30
GETUPDATES_SOCKET_SLACK_SEC = 15
POLL_BACKOFF_MAX_SEC = 60
POLL_FAIL_EXIT_STREAK = 30
POLL_FAIL_EXIT_SEC = 600
_POLL_FAIL_STREAK = 0
_POLL_FAIL_MONO = None
_SECRET_URL_RE = re.compile(r"https?://\S+", re.I)
_SECRET_BOT_RE = re.compile(r"\d{6,}:[A-Za-z0-9_-]{8,}")


def _redact_log_text(text):
    cleaned = _SECRET_URL_RE.sub("<redacted-url>", str(text))
    cleaned = _SECRET_BOT_RE.sub("<redacted>", cleaned)
    return cleaned[:200]


def _safe_failure_text(exc):
    """예외 종류·HTTP code·errno·reason 만. URL 과 토큰은 넣지 않는다."""
    reason = getattr(exc, "reason", None)
    errno_no = getattr(exc, "errno", None)
    if errno_no is None and isinstance(reason, BaseException):
        errno_no = getattr(reason, "errno", None)
    code = getattr(exc, "code", None)
    if isinstance(reason, BaseException):
        detail = getattr(reason, "strerror", None) or ""
        if not detail and reason.args:
            detail = str(reason.args[0])
        reason_text = type(reason).__name__
        if detail:
            reason_text = f"{reason_text}: {detail}"
    elif reason not in (None, ""):
        reason_text = str(reason)
    else:
        reason_text = ""
    parts = [type(exc).__name__]
    if code is not None:
        parts.append(f"code={code}")
    if errno_no is not None:
        parts.append(f"errno={errno_no}")
    if reason_text:
        parts.append(_redact_log_text(reason_text))
    return " ".join(parts)


def poll_backoff_seconds(streak):
    """연속 실패 1회부터 1, 2, 4, … 최대 60초."""
    streak = int(streak)
    if streak < 1:
        return 0
    return min(POLL_BACKOFF_MAX_SEC, 2 ** min(streak - 1, 6))


def poll_failure_should_exit(streak, elapsed):
    return int(streak) >= POLL_FAIL_EXIT_STREAK or float(elapsed) >= POLL_FAIL_EXIT_SEC


def _reset_poll_failures():
    global _POLL_FAIL_STREAK, _POLL_FAIL_MONO
    _POLL_FAIL_STREAK = 0
    _POLL_FAIL_MONO = None


def _record_poll_success():
    _reset_poll_failures()
    now = time.time()
    health_mark(last_poll_at=now, last_poll_ok_at=now, poll_fail_streak=0)


def _record_poll_failure():
    """실패 간격을 늘리고, 10분이거나 30회면 비-0 으로 종료한다."""
    global _POLL_FAIL_STREAK, _POLL_FAIL_MONO
    now_m = time.monotonic()
    if _POLL_FAIL_STREAK <= 0 or _POLL_FAIL_MONO is None:
        _POLL_FAIL_MONO = now_m
    _POLL_FAIL_STREAK += 1
    elapsed = now_m - _POLL_FAIL_MONO
    health_mark(last_poll_at=time.time(), poll_fail_streak=_POLL_FAIL_STREAK)
    if poll_failure_should_exit(_POLL_FAIL_STREAK, elapsed):
        print(
            f"{LOG_KEY} getUpdates 연속 실패 streak={_POLL_FAIL_STREAK} "
            f"elapsed={elapsed:.0f}s — 감독 재시작을 위해 종료",
            file=sys.stderr,
        )
        raise SystemExit(1)
    time.sleep(poll_backoff_seconds(_POLL_FAIL_STREAK))


# T-261206-147: 429 공유 쿨다운(flood gate). 글 발신은 공유 발신기 경유라 공유 스탬프
# (scripts/lib/telegram_send_throttle.py)로 덮이지만, tg() 직송 길(입력 중 표시·버튼 고치기·
# 알림 삭제·카드 고정)은 스탬프 밖이라 차단 중에도 같은 봇을 계속 때렸다(입력 중 표시는 4초마다).
# 기존 스탬프(cooldown_arm/cooldown_active)를 같이 쓴다 — 새 스탬프 형식은 만들지 않는다.
# 끄기: CURSOR_BRIDGE_FLOOD_GATE=0 (예전 동작). 관문은 main() 에서만 켠다.
FLOOD_GATE_ENV = "CURSOR_BRIDGE_FLOOD_GATE"
FLOOD_GATE_MARGIN_SECONDS = 2.0
# 이 초를 넘는 retry_after 는 자지 않고 바로 돌려준다. 이하는 기다렸다 다시 부른다.
FLOOD_GATE_WAIT_CAP_SECONDS = 61.0
FLOOD_GATE_MAX_WAITS = 2
# 공유 쿨다운을 보지 않는 길: 수신(getUpdates 는 자기 retry_after 대로)·파일 메타 조회·버튼 응답.
FLOOD_GATE_EXEMPT_METHODS = frozenset({"getUpdates", "getFile", "answerCallbackQuery"})
# 기다렸다 다시 부르지 않는 길: 입력 중 표시는 4초 뒤 다음 틱이 온다.
FLOOD_GATE_NO_RETRY_METHODS = frozenset({"sendChatAction"})
# 쿨다운 만기 뒤 보관분(최종 답·승인 카드)을 한 통씩 내보내는 간격과, 그 감속을 유지하는 시간.
FLOOD_GATE_DRAIN_INTERVAL_SECONDS = 5.0
FLOOD_GATE_DRAIN_QUIET_SHORT_SECONDS = 15.0
FLOOD_GATE_DRAIN_QUIET_LONG_SECONDS = 90.0
FLOOD_GATE_POLL_SLICE_SECONDS = 30.0
# 정책 파일을 못 읽을 때만 쓰는 브릿지 전용 키(env 이름 꼴의 문자열일 뿐, 값을 읽지 않는다).
FLOOD_GATE_FALLBACK_KEY = "CUB_BOT_TOKEN"
# 빈 목록 = 공유 쿨다운 꺼짐(예전 동작). 제자리에서 고치지 않는다 — 켤 때는 새 목록을 넣는다.
_FLOOD_GATE_KEYS = []
_FLOOD_GATE_THROTTLE = None
_FLOOD_GATE_LOCK = threading.Lock()
_FLOOD_GATE_STATE = {
    "blocked": False,
    "blocked_long": False,
    "drain_active": False,
    "drain_quiet": FLOOD_GATE_DRAIN_QUIET_SHORT_SECONDS,
    "drain_mark": 0.0,
    "drain_next": 0.0,
    "logged": {},
}


def flood_gate_env_enabled():
    return (os.environ.get(FLOOD_GATE_ENV) or "").strip() != "0"


def flood_gate_throttle_module():
    """공유 스탬프 모듈을 늦게 싣는다. 없거나 깨졌으면 None — 브릿지는 예전 동작으로 돈다."""
    global _FLOOD_GATE_THROTTLE
    if _FLOOD_GATE_THROTTLE is None:
        try:
            path = os.path.join(SCRIPT_DIR, "lib", "telegram_send_throttle.py")
            spec = importlib.util.spec_from_file_location("telegram_send_throttle", path)
            if spec is None or spec.loader is None:
                return None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _FLOOD_GATE_THROTTLE = module
        except Exception:  # noqa: BLE001 — 감속기 부재가 브릿지를 죽이면 안 된다
            return None
    return _FLOOD_GATE_THROTTLE


def cursor_flood_gate_keys(node):
    """이 노드 커서 봇에 공유 발신기가 쓰는 route["token_env"] 문자열 (토큰값 아님, env 이름).

    발신기 경로 규칙(Routes.token_env, engine=cursor)과 같은 규칙: 노드별 cursor_bot_token_env,
    없으면 패턴(CURSOR_BOT_TOKEN_<NODE_KEY>). 정책 파일을 못 읽거나 노드를 못 찾으면
    브릿지 전용 키만 남는다 — 그때는 직송 길끼리만 멈추고 공유 발신기와는 스탬프가 갈린다.
    """
    policy_path = os.environ.get("CUB_ROUTES_POLICY_JSON") or os.path.join(
        os.path.dirname(SCRIPT_DIR), "policy", "routes.json"
    )
    primary = ""
    try:
        with open(policy_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        telegram = payload.get("telegram") or {}
        nodes = payload.get("nodes") or {}
        wanted = str(node or "").strip().lower()
        cfg = nodes.get(node) or {}
        if not cfg and wanted:
            for key, candidate in nodes.items():
                if not isinstance(candidate, dict):
                    continue
                names = {
                    str(key).lower(),
                    str(candidate.get("node_key") or "").lower(),
                    str(candidate.get("ssh_alias") or "").lower(),
                }
                names.update(str(alias).lower() for alias in (candidate.get("aliases") or []))
                if wanted in names:
                    cfg = candidate
                    break
        pattern = str(telegram.get("bot_token_env_pattern_cursor") or "CURSOR_BOT_TOKEN_<NODE_KEY>")
        node_key = str(cfg.get("node_key") or "").upper()
        primary = str(cfg.get("cursor_bot_token_env") or "") or (
            pattern.replace("<NODE_KEY>", node_key) if node_key else ""
        )
    except Exception:  # noqa: BLE001
        primary = ""
    return [primary or FLOOD_GATE_FALLBACK_KEY]


def enable_shared_flood_gate(node=None):
    """공유 스탬프를 켠다. CURSOR_BRIDGE_FLOOD_GATE=0 이거나 감속기 모듈이 없으면 꺼진 채(예전 동작)."""
    global _FLOOD_GATE_KEYS
    _FLOOD_GATE_KEYS = []
    if not flood_gate_env_enabled():
        return False
    if flood_gate_throttle_module() is None:
        print(f"{LOG_KEY} flood gate 꺼짐: telegram_send_throttle 못 읽음", file=sys.stderr)
        return False
    _FLOOD_GATE_KEYS = cursor_flood_gate_keys(NODE_KEY if node is None else node)
    return bool(_FLOOD_GATE_KEYS)


def flood_gate_remaining():
    """공유 쿨다운이 남은 초. 0 = 보내도 된다. 관문이 꺼져 있으면 늘 0."""
    if not _FLOOD_GATE_KEYS:
        return 0.0
    throttle = flood_gate_throttle_module()
    if throttle is None:
        return 0.0
    # 대화방 키 + 봇 키를 같이 보는 cooldown_active(읽기 전용)가 있으면 그것, 없으면 예전 판독기.
    reader = getattr(throttle, "cooldown_active", None) or getattr(throttle, "cooldown_remaining", None)
    if reader is None:
        return 0.0
    longest = 0.0
    for key in _FLOOD_GATE_KEYS:
        try:
            left = reader(key, str(CHAT_ID))
        except Exception:  # noqa: BLE001 — 스탬프 읽기 실패는 통과(fail-open)
            left = None
        if left is not None and left > longest:
            longest = float(left)
    return longest


def _flood_gate_arm(retry_after):
    """429 를 받았다 — 같은 봇을 겨누는 다른 발신 프로세스(공유 발신기 등)도 멈추게 한다."""
    throttle = flood_gate_throttle_module()
    if throttle is None:
        return
    seconds = max(0.0, float(retry_after)) + FLOOD_GATE_MARGIN_SECONDS
    for key in _FLOOD_GATE_KEYS:
        try:
            throttle.cooldown_arm(key, str(CHAT_ID), seconds)
        except Exception as exc:  # noqa: BLE001
            print(f"{LOG_KEY} flood gate 스탬프 실패: {type(exc).__name__}", file=sys.stderr)


def _flood_gate_note_blocked(remaining):
    with _FLOOD_GATE_LOCK:
        _FLOOD_GATE_STATE["blocked"] = True
        if remaining > FLOOD_GATE_WAIT_CAP_SECONDS + FLOOD_GATE_MARGIN_SECONDS:
            _FLOOD_GATE_STATE["blocked_long"] = True


def _flood_gate_log_drop(what, remaining):
    """쿨다운 중 버린 호출 로그. 같은 길은 1분에 1줄(입력 중 표시가 4초마다 온다)."""
    now = time.monotonic()
    with _FLOOD_GATE_LOCK:
        logged = _FLOOD_GATE_STATE["logged"]
        last = logged.get(what)
        if last is not None and now - last < 60:
            return
        logged[what] = now
    print(f"{LOG_KEY} {what} 버림: flood 쿨다운 {remaining:.0f}s 남음", file=sys.stderr)


def _flood_retry_after(exc, default=3.0):
    """429 응답에서 대기 초: body JSON parameters.retry_after → Retry-After 헤더 → default."""
    try:
        payload = json.loads(exc.read().decode("utf-8", errors="replace"))
        value = (payload.get("parameters") or {}).get("retry_after")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            return float(value)
    except Exception:  # noqa: BLE001
        pass
    try:
        raw = exc.headers.get("Retry-After") if getattr(exc, "headers", None) is not None else None
        if raw is not None:
            return max(0.0, float(raw))
    except Exception:  # noqa: BLE001
        pass
    return default


def _flood_drain_pass(what, *, droppable):
    """쿨다운이 풀린 직후의 감속. True = 보내도 된다.

    막혀 있던 동안 미뤄진 보관분(영수증 없는 최종 답·다시 띄울 승인 카드)이 만기와 동시에
    몰려 나가면 곧바로 다시 429 다. 보관분은 5초 간격으로 한 통씩 내보내고, 그동안
    진행 고치기 같은 버려도 되는 호출은 버린다.
    """
    if not _FLOOD_GATE_KEYS:
        return True
    state = _FLOOD_GATE_STATE
    with _FLOOD_GATE_LOCK:
        now = time.monotonic()
        if state["blocked"]:
            state["drain_quiet"] = (
                FLOOD_GATE_DRAIN_QUIET_LONG_SECONDS
                if state["blocked_long"]
                else FLOOD_GATE_DRAIN_QUIET_SHORT_SECONDS
            )
            state["blocked"] = False
            state["blocked_long"] = False
            state["drain_active"] = True
            state["drain_mark"] = now
            state["drain_next"] = now
            state["logged"] = {}
        if not state["drain_active"]:
            return True
        if now - state["drain_mark"] >= state["drain_quiet"]:
            state["drain_active"] = False
            return True
        if droppable:
            wait = 0.0
        else:
            slot = max(now, state["drain_next"])
            state["drain_next"] = slot + FLOOD_GATE_DRAIN_INTERVAL_SECONDS
            state["drain_mark"] = slot
            wait = slot - now
    if droppable:
        print(f"{LOG_KEY} {what} 버림: flood 쿨다운 뒤 보관분 내보내는 중", file=sys.stderr)
        return False
    if wait > 0:
        print(f"{LOG_KEY} {what} {wait:.0f}s 뒤로: flood 쿨다운 뒤 보관분 내보내는 중", file=sys.stderr)
        time.sleep(wait)
    return True


def _poll_flood_wait(retry_after):
    """getUpdates 429: 자기 retry_after 대로 쉰다. 실패 연속 계수(재시작)에는 넣지 않는다 —
    차단 중 10분마다 다시 떠서 기동 호출로 같은 봇을 또 때리는 일을 막는다."""
    deadline = time.monotonic() + max(0.0, float(retry_after)) + FLOOD_GATE_MARGIN_SECONDS
    print(f"{LOG_KEY} getUpdates 429 retry_after={float(retry_after):.0f}s — 그만큼 쉰다", file=sys.stderr)
    health_mark(last_poll_at=time.time(), poll_flood_until=time.time() + float(retry_after))
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, FLOOD_GATE_POLL_SLICE_SECONDS))


# T-261224-015: 글 속 주소를 텔레그램 서버가 미리보기로 열지 않게 한다. 숨은 글에 속은 AI 가 비밀을 넣은
#   주소를 답에 적으면, 아무도 누르지 않아도 그 비밀이 새어 나간다. 이 칸은 아래 두 메서드만 받는다
#   (사진·파일 설명에는 미리보기가 없다). 보관함·버스·원장의 값은 그대로 두고 나가기 직전에만 붙인다.
LINK_PREVIEW_METHODS = frozenset({"sendMessage", "editMessageText"})


def without_link_preview(method, params):
    if method not in LINK_PREVIEW_METHODS:
        return params
    return {**params, "link_preview_options": '{"is_disabled": true}'}


def tg(method, timeout=60, **params):
    long_poll = params.pop("long_poll_timeout", None)
    socket_timeout = timeout
    if long_poll is not None:
        params["timeout"] = long_poll
        socket_timeout = max(float(timeout), float(long_poll) + GETUPDATES_SOCKET_SLACK_SEC)
    if DRY_RUN or not API:
        return {"ok": True, "result": []}
    gate = bool(_FLOOD_GATE_KEYS)
    gated = gate and method not in FLOOD_GATE_EXEMPT_METHODS
    if gated:
        # 직송 길은 전부 버려도 되는 호출(입력 중 표시·버튼 고치기·삭제·고정)이다 — 보관하지 않는다.
        remaining = flood_gate_remaining()
        if remaining > 0:
            _flood_gate_note_blocked(remaining)
            _flood_gate_log_drop(f"tg {method}", remaining)
            return {}
    qs = urllib.parse.urlencode({k: v for k, v in without_link_preview(method, params).items() if v is not None})
    url = f"{API}/{method}" + (f"?{qs}" if qs else "")
    flood_waits = 0
    while True:
        try:
            with urllib.request.urlopen(url, timeout=socket_timeout) as r:
                return json.loads(r.read().decode())
        except Exception as exc:  # noqa: BLE001
            if gate and getattr(exc, "code", None) == 429:
                retry_after = _flood_retry_after(exc)
                failed = {"ok": False, "error_code": 429, "retry_after": retry_after}
                if not gated:
                    # getUpdates 는 폴러가 자기 retry_after 대로 쉰다. 버튼 응답·파일 조회는 자지 않는다.
                    print(f"{LOG_KEY} tg {method} 429 retry_after={retry_after:.0f}s", file=sys.stderr)
                    return failed
                # 짧은 429 도 스탬프를 남긴다 — 공유 발신기가 그 사이 같은 봇을 때리지 않게.
                _flood_gate_arm(retry_after)
                _flood_gate_note_blocked(retry_after + FLOOD_GATE_MARGIN_SECONDS)
                if (
                    retry_after > FLOOD_GATE_WAIT_CAP_SECONDS
                    or method in FLOOD_GATE_NO_RETRY_METHODS
                    or flood_waits >= FLOOD_GATE_MAX_WAITS
                ):
                    print(
                        f"{LOG_KEY} tg {method} 429 retry_after={retry_after:.0f}s — 기다리지 않고 돌려준다",
                        file=sys.stderr,
                    )
                    return failed
                flood_waits += 1
                wait = retry_after + FLOOD_GATE_MARGIN_SECONDS
                print(
                    f"{LOG_KEY} tg {method} 429 — {wait:.0f}s 기다렸다 다시 "
                    f"({flood_waits}/{FLOOD_GATE_MAX_WAITS})",
                    file=sys.stderr,
                )
                time.sleep(wait)
                continue
            print(f"{LOG_KEY} tg {method} 실패: {_safe_failure_text(exc)}", file=sys.stderr)
            return {}


def _tmux(*args, input_text=None):
    if acp_enabled():
        raise RuntimeError("ACP transport must not send TUI keys")
    if ide_enabled():
        raise RuntimeError("IDE transport must not send TUI keys")
    cmd = ["tmux", "-L", TMUX_SOCKET, *args]
    return subprocess.run(
        cmd,
        input=input_text,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )


def tui_session_alive():
    proc = _tmux("has-session", "-t", TMUX_SESSION)
    return proc.returncode == 0


def tui_dead_message():
    return f"커서 TUI 창({TMUX_SESSION})이 꺼져 있습니다. 그 창을 다시 열어 주세요."


def _tui_send_submit_key():
    if getattr(_COMPOSER_LOCK_HELD, "auto_clear", False):
        _context_guard_assert_pending_clear()
    proc = _tmux("send-keys", "-t", TMUX_PANE, TUI_SUBMIT_KEY)
    if getattr(proc, "returncode", 0) not in (0, None):
        print(
            f"{LOG_KEY} 제출키 실패 rc={proc.returncode} key={TUI_SUBMIT_KEY}",
            file=sys.stderr,
        )
    return proc


def _tui_waiting_chrome_row(screen):
    """visible pane 에서 `Waiting  N tokens` 줄 번호. 없으면 -1.

    T-260901-032 Athena 실측: pane h=24 alt=0 고정인데 wait_row 가 4 ↔ -1 로
    잠기면 본문 한 줄이 위아래로 점프한다. 4 vs 5 가 아니라 4 vs 없음.
    """
    for i, ln in enumerate((screen or "").splitlines()):
        if "Waiting" in ln and "token" in ln.lower():
            return i
    return -1


def _tui_repl_shows_turn_started(screen=None):
    """jsonl 이 늦을 때 턴이 시작됐는지 — 답 본문은 안 읽는다 (그록 T-260830-052).

    빈 화면·capture 실패 = 시작 증거 없음. Cursor 마커 = Waiting+token 크롬.
    enter steer / Esc:cancel 은 오버레이라 턴 시작이 아니다.
    """
    if screen is None:
        screen = _tui_capture_pane()
    if not (screen or "").strip():
        return False
    return _tui_waiting_chrome_row(screen) >= 0


def classify_tui_waiting_layout(wait_rows, *, heights=None, alts=None):
    """한 줄 점프 계측 분류. Athena 영상 SoT = waiting-chrome-layout-loop.

    heights 가 변하면 pane-height, alt 0↔1 이면 alternate-screen,
    wait 가 인접 행(4 vs 5)이면 row-off-by-one.
    {-1, N} (N>=0) 이면 크롬이 통째로 꺼졌다 켜진 layout-loop.
    옛 가설은 N=4, Athena 17:30 실측은 N=6.
    """
    waits = {int(w) for w in (wait_rows or [])}
    hs = {str(h) for h in (heights or []) if h is not None and str(h) != ""}
    als = {str(a) for a in (alts or []) if a is not None and str(a) != ""}
    if len(hs) > 1:
        return "pane-height"
    if "0" in als and "1" in als:
        return "alternate-screen"
    if waits in ({3, 4}, {4, 5}, {5, 6}):
        return "row-off-by-one"
    if -1 in waits and len(waits) == 2:
        other = next(iter(waits - {-1}))
        if other >= 0:
            return "waiting-chrome-layout-loop"
    return "stable"


def _tui_more_below_visible(screen):
    """스크롤바 `↓ more below` 가 보이면 True. wait_row 와 잠금걸음 (Athena 17:30)."""
    return "more below" in (screen or "").lower()


_LAYOUT_PREV_WAIT_ROW = -2


def _tui_layout_skip_keys(screen):
    """Waiting 크롬·more-below·직전 크롬 프레임이면 TUI 키 금지.

    Athena 17:30: wait_row {-1,6} 과 more-below 가 같이 켜졌다 꺼진다.
    -1 본문 프레임에서 Space/Enter 를 쏘면 크롬이 다시 켜져 한 줄이 점프한다.
    """
    global _LAYOUT_PREV_WAIT_ROW
    row = _tui_waiting_chrome_row(screen)
    more = _tui_more_below_visible(screen)
    prev = _LAYOUT_PREV_WAIT_ROW
    _LAYOUT_PREV_WAIT_ROW = row
    if row >= 0 or more:
        return True
    if prev >= 0 and row < 0:
        return True
    return False


def _tui_compose_line(screen):
    """Read the input row, excluding slash-menu selection rows in any language.

    Menu rows contain a command token followed by a description column. They
    can be below the composer and use the same arrow; never use their label as
    user input. A menu without a visible composer is unknown.
    """
    for line in reversed((screen or "").splitlines()):
        match = re.match(r"^ {0,2}(?:→|->)\s?(.*)$", line)
        if not match:
            continue
        value = match.group(1).strip()
        if re.match(r"^/[^\s]+\s{2,}\S", value):
            continue
        return value
    return ""


def _tui_compose_is_placeholder(screen):
    """Plan, search / Add a follow-up 자리표시면 True — 여기엔 Enter 금지."""
    line = _tui_compose_line(screen)
    if not line:
        return True
    low = line.lower()
    if low.startswith("add a follow-up"):
        return True
    if low.startswith("plan, search"):
        return True
    return False


def _tui_compose_shows_idle_placeholder(screen):
    """확인된 idle compose. 빈 화면·출처 불명 → 줄은 placeholder 가 아니다.

    `_tui_compose_is_placeholder` 는 제출 Enter 금지용이라 빈 화면도 True 다.
    context-guard 는 그 계약을 쓰면 안 된다 (T-260907-019).
    """
    line = _tui_compose_line(screen)
    if not line:
        return False  # unknown compose
    low = line.lower()
    if low.startswith("add a follow-up"):
        return True
    if low.startswith("plan, search"):
        return True
    return False


def _tui_pane_shows_guard_busy(screen):
    """TUI 가 턴·오버레이·중단키를 보여 주면 True. harvest parser 는 건드리지 않는다."""
    if _tui_repl_shows_turn_started(screen):
        return True
    if _tui_pane_shows_steer_overlay(screen):
        return True
    if _tui_pane_shows_approval_overlay(screen):
        return True
    if _tui_pane_shows_choice_menu(screen):
        return True
    if _tui_pane_shows_model_picker(screen):
        return True
    tail = "\n".join((screen or "").splitlines()[-16:])
    low = tail.lower()
    if "ctrl+c" in low or "ctrl-c" in low or "⌃c" in tail or "to stop" in low:
        return True
    if re.search(r"(?i)\bgenerating\b", tail) or re.search(r"(?i)\bthinking\b", tail):
        return True
    if re.search(r"(?i)\brunning\b", tail) and "run everything" not in low:
        return True
    # 2026-09-07 live: `Reading  79.29k tokens` / `Grepping  75.94k tokens`
    # 은 Waiting 크롬이 아닌데 placeholder 와 같이 떠 있다.
    if re.search(
        r"(?i)\b(?:reading|grepping|searching|running|waiting)\b[^\n]*\btokens\b",
        screen or "",
    ):
        return True
    return False


def _tui_is_reset_prompt(prompt):
    token = (prompt or "").strip().split(maxsplit=1)
    if not token:
        return False
    return token[0].lower() in TUI_RESET_TOKENS


def _tui_is_native_slash_prompt(prompt):
    """Cursor TUI 슬래시(/clear·/new·/context). 스킬 팔레트와 구분한다."""
    token = (prompt or "").strip().split(maxsplit=1)
    if not token:
        return False
    return token[0].lower().split("@", 1)[0] in TUI_NATIVE_SLASH_TOKENS


def _tui_pane_shows_steer_overlay(screen):
    """Cursor follow-up/steer 오버레이가 떠 있으면 True (post-#2100 실측 마커)."""
    text = screen or ""
    low = text.lower()
    if "enter steer" in low or "esc cancel" in low:
        return True
    # "Add a follow-up" 은 유휴 입력칸. 복수 follow-ups 박스만 overlay.
    if "follow-ups" in low:
        return "○" in text or "enter steer" in low
    return False


def _tui_active_approval_text(screen):
    """과거 대화/일반 상태줄을 걷어낸 현재 Approval 후보 영역."""
    lines = (screen or "").splitlines()
    active_start = 0
    for idx, line in enumerate(lines):
        idle_compose = re.match(
            r"^\s*(?:→|->)\s*(?:add a follow-up|plan,\s*search)\b",
            line,
            re.IGNORECASE,
        )
        ordinary_status = (
            "run everything" in line.lower()
            and "shift+tab" not in line.lower()
        )
        if idle_compose or ordinary_status:
            active_start = idx + 1
    return "\n".join(lines[active_start:]).strip()


def _tui_pane_shows_approval_overlay(screen):
    """Cursor tool-approval 모달. Space/Enter 는 Run(y) 이지 compose 제출이 아니다.

    Athena 2026-09-02 22:17: Approval 1 of 5 + `rtk ls` 위에 cub 이
    Space/paste/Enter 를 넣어 입력을 가로채고 창이 먹통이 됐다.
    과거 대화에 남은 Approval 문구는 현재 compose 아래 상태줄의
    Run Everything 과 결합해 모달로 오인하면 안 된다 (T-260903-006).
    """
    low = _tui_active_approval_text(screen).lower()
    return bool(
        re.search(r"(?m)^\s*approval\s+\d+\s+of\s+\d+\s*$", low)
        and re.search(r"(?m)^\s*run this command\?\s*$", low)
        and re.search(r"(?m)^\s*(?:→\s*)?run \(once\)", low)
        and "to switch approval" in low
    )


def _tui_approval_signature(screen):
    """현재 모달이 callback 생성 뒤 바뀌지 않았는지 확인하는 짧은 서명."""
    active = _tui_active_approval_text(screen)
    if not active or not _tui_pane_shows_approval_overlay(screen):
        return ""
    normalized = "\n".join(line.rstrip() for line in active.splitlines()).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:20]


# Letter-key menus: `▶ [a] Approve all` / `[c] Continue without` / hint line.
_CHOICE_OPTION_RE = re.compile(
    r"(?:[▶▸]\s*)?\[([A-Za-z])\]\s+(.+?)(?=\s*/\s*\[|$)"
)
_CHOICE_HINT_RE = re.compile(
    r"(?i)(?:use\s+arrow\s+keys|press\s+the\s+key\s+shown|press\s+the\s+(?:letter|key)\b)"
)
_CHOICE_MCP_LABEL_RE = re.compile(
    r"(?i)approve all|continue without|\bquit\b|\ballow\b|\bdeny\b"
)
_IDLE_COMPOSE_LINE_RE = re.compile(
    r"^\s*(?:→|->)\s*(?:add a follow-up|plan,\s*search)\b",
    re.IGNORECASE,
)


def _tui_parse_choice_options(text):
    """Parse `[x] label` rows. MVP: MCP/Aside style letter menus, not full-screen UIs."""
    options = []
    seen = set()
    for line in (text or "").splitlines():
        for match in _CHOICE_OPTION_RE.finditer(line.strip()):
            key = match.group(1).lower()
            label = re.sub(r"\s+", " ", match.group(2)).strip(" ·-–—/")
            if not key or key in seen or len(label) < 2 or label.startswith("/"):
                continue
            seen.add(key)
            options.append({"key": key, "label": label[:60]})
    return options


def _tui_choice_region(screen):
    """Active overlay text. Do not pick historical `[a]` lines above idle compose."""
    lines = (screen or "").splitlines()
    start = 0
    saw_idle = False
    for idx, line in enumerate(lines):
        if _IDLE_COMPOSE_LINE_RE.match(line):
            start = idx + 1
            saw_idle = True
    region = lines[start:] if start else lines
    text = "\n".join(region)
    if _tui_parse_choice_options(text) or saw_idle:
        return text
    return "\n".join(lines[-24:])


def _tui_choice_menu(screen):
    """Letter-key choice overlay, or None. Tool-approval / model picker stay separate."""
    if _tui_pane_shows_approval_overlay(screen) or _tui_pane_shows_model_picker(screen):
        return None
    text = _tui_choice_region(screen)
    options = _tui_parse_choice_options(text)
    if len(options) < 2:
        return None
    hinted = bool(_CHOICE_HINT_RE.search(text))
    pointer = "▶" in text or "▸" in text
    mcpish = any(_CHOICE_MCP_LABEL_RE.search(item["label"]) for item in options)
    if not (hinted or pointer or mcpish):
        return None
    return {"options": options, "text": text}


def _tui_pane_shows_choice_menu(screen):
    return bool(_tui_choice_menu(screen))


def _tui_choice_signature(screen):
    menu = _tui_choice_menu(screen)
    if not menu:
        return ""
    payload = "|".join(f"{item['key']}:{item['label']}" for item in menu["options"])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


# ── 키가 창에 닿는가 (T-261225-086) ─────────────────────────────────────────
# 위의 승인·선택 판정은 폰 버튼용이라 `Approval 1 of N` 이 있는 화면만 승인으로 본다. 저장소의 커서 2026.12.04
# 실물 화면에서 창이 하나뿐인 허가와 질문 카드는 그 줄이 없다. 키를 넣어도 되는지는 아래로 따로 정한다.
#   1. 창이 떠 있으면 붙이지 않고 키도 넣지 않는다.
#   2. 첫 제출키는 붙인 글이 입력칸에 보일 때만 친다.
#   3. 막힌 글은 대기열 맨 앞에 남고, 창이 닫힌 뒤 한 번 들어간다.
# 입력칸은 두 모양이다: 화살표(→) 줄, 그리고 cursor-agent 가 그록을 가리키는 컴퓨터의 상자(╭ │ ❯ ╰).
# 둘 다 안 보이는 모르는 화면에서는 Space 없이 붙이고, 우리 글이 화면에 새로 나타날 때만 친다. 입력칸이 보이다가
# 사라졌으면 창이 그 자리에 뜬 것이므로 치지 않는다. 화면을 본 뒤 키가 닿기까지의 짧은 틈에 뜬 창은 막지 못한다.
_DIALOG_HEAD_RE = re.compile(
    r"^[^\w\n]*(?:(?:Run this command(?: outside the sandbox)?|Run this MCP tool|Delete this file"
    r"|Write to this file|Read this file|Allow this web search|Allow this web fetch|Proceed with this edit)\?"
    r"|Question \d+ of \d+)[^\w\n]*$"
)
# 고른 보기도 입력칸처럼 화살표로 시작한다. 보기는 누를 키로 끝난다.
_DIALOG_KEY_RE = re.compile(r"\((?:shift\+tab|tab|enter|esc|\w)(?: or (?:esc|\w))*\)\W*$", re.IGNORECASE)
# 입력칸 모양이지만 다른 것을 묻는 칸. 여기에 낸 글은 새 메시지가 아니다.
_DIALOG_HINTS = ("waiting for decision (y/n", "approve mode switch (y/n", "answer questions (enter",
                 "tell the agent what to do instead (enter")
_COMPOSE_ROW_RE = re.compile(r"^ {0,3}(?:→|->)(?: (.*)|)$")
_COMPOSE_STOP_HINT_RE = re.compile(r"\s{2,}(?:ctrl\+c|ctrl-c|⌃c) to stop\s*$", re.IGNORECASE)
_COMPOSE_BOTTOM_RE = re.compile(r"^\s*▀{3,}")
# 상자 입력칸을 쓰는 화면의 허가·질문 카드. 입력칸을 밀어내고 그 자리에 굵은 세로줄로 보기를 그린다.
_CARD_OPTION_RE = re.compile(r"^\s*┃\s+(?:\w\s+)?(?:\([○●]\)|\[[^\]]\])\s")
_BLANKS_RE = re.compile(r"[\s\u200b-\u200d\u2060\ufe0e\ufe0f\ufeff]+")
_COMPOSE_CHIP_RE = re.compile(r"\[(?:Image|Pasted)[^\]\n]*\]")  # 사진 길 등은 이 한 조각으로 그려진다
_COMPOSE_WAIT_TRIES = 30  # 0.1초마다
_COMPOSE_GONE_TRIES = 5  # 0.1초마다
_COMPOSE_TAIL = 12  # 긴 글은 끝 몇 줄만 보인다
_DIALOG_HOLD_POLL_SEC = 0.5
_HELD_TRIES_MAX = 3
# 막혀서 아직 못 낸 글 하나. {"text", "pasted": 붙인 조각 수, "submitted": 제출키를 쳤는가, "tries",
# "unseen": 모르는 화면에 붙였는데 글이 안 나타났다, "chips": 붙이기 앞에 입력칸에 있던 [Pasted …] 표시 수}
_TUI_HELD = {}
# 안내를 이미 보낸 창. 같은 창에는 한 번만 보낸다.
_DIALOG_TOLD = {}


class TuiDialogBlocked(RuntimeError):
    """창이 떠 있거나 우리 글이 입력칸에 안 보여 키를 넣지 않았다. submitted=True 는 제출키를 친 뒤에 창을 본 것이다."""

    def __init__(self, reason, *, submitted=False):
        super().__init__(reason)
        self.submitted = submitted


def _squash(text):
    """줄바꿈 자리와 안 보이는 글자는 화면이 정하므로 빼고 견준다."""
    return _BLANKS_RE.sub("", text or "")


def _tui_is_dialog_option(lines, index, ours):
    """화살표 줄이 창의 보기인가. `(y)` 로 끝나는 사용자 글을 보기로 읽지 않게 이웃 줄까지 본다."""
    if not _DIALOG_KEY_RE.search(lines[index]):
        return False
    if ours and _squash(_COMPOSE_ROW_RE.match(lines[index]).group(1)) in ours:
        return False
    if any(_DIALOG_KEY_RE.search(line) for line in lines[max(0, index - 1):index] + lines[index + 1:index + 2]):
        return True
    for line in reversed(lines[:index]):
        if not line.strip():
            return False
        if _DIALOG_HEAD_RE.match(line):
            return True
    return False


def _tui_is_card(lines):
    return sum(bool(_CARD_OPTION_RE.match(line)) for line in lines) >= 2


def _tui_box_composer(lines):
    """맨 아래의 온전한 상자 입력칸. (아랫줄 번호, 글의 줄들). 없으면 (-1, [])."""
    rows = [line.strip() for line in lines]
    bottom = next((i for i in range(len(rows) - 1, -1, -1) if rows[i].startswith("╰")), 0)
    top = bottom
    while top and rows[top - 1].startswith("│"):
        top -= 1
    if not top or top == bottom or not rows[top - 1].startswith("╭"):
        return -1, []
    below = [row for row in rows[bottom + 1:] if row]
    # 상자 아래에 카드가 있거나 글이 이어지면 입력칸이 아니라 대화에 그려진 상자다.
    if any(row.startswith("┃") for row in below) or not rows[top].startswith("│ ❯") and len(below) > 1:
        return -1, []
    text = [row[1:].removesuffix("│").strip() for row in rows[top:bottom]]
    text[0] = text[0].removeprefix("❯").strip()
    return bottom, text  # box composer


def _tui_submit_view(screen, ours=""):
    """지금 키가 어디에 닿는가. (종류, 입력칸 글)

    blank = 견줄 화면이 없다 · dialog = 창 · composer = 입력칸 · unknown = 입력칸이 안 보이는 모르는 화면.
    ours = 우리가 붙인 글. 그 글에 든 창 문구를 창으로 읽지 않는다.
    """
    lines = [line.replace("\u00a0", " ").rstrip() for line in (screen or "").splitlines()]
    if not any(lines):
        return "blank", ""
    if _tui_pane_shows_model_picker(screen):
        return "dialog", ""
    ours = _squash(ours)
    top, menu = None, ""
    bottom, box = _tui_box_composer(lines)
    for index in range(len(lines) - 1, bottom, -1):
        row = _COMPOSE_ROW_RE.match(lines[index])
        if not row:
            continue
        value = (row.group(1) or "").strip()
        if re.match(r"^/[^\s]+\s{2,}\S", value):
            menu = menu or value.split()[0]  # 명령 목록에서 고른 줄
            continue
        if _tui_is_dialog_option(lines, index, ours):
            return "dialog", ""
        top = index
        break
    # 입력칸이 어디서 끝나는지 모를 때, 우리 글에 든 줄은 창으로 세지 않는다.
    others = [line for line in lines[(bottom if top is None else top) + 1:]
              if not line or _squash(line).strip("│┃❯") not in ours]
    if top is None:
        tail = "\n".join(others)
        if (any(_DIALOG_HEAD_RE.match(line) for line in others) or _tui_pane_shows_approval_overlay(tail)
                or _tui_pane_shows_choice_menu(tail) or _tui_is_card(others)):  # card
            return "dialog", ""
        if not box:
            return ("composer", menu) if menu else ("unknown", "")
        first, rest = box[0], box[1:]
    else:
        bottom = next((i for i in range(top, len(lines)) if _COMPOSE_BOTTOM_RE.match(lines[i])), None)
        tail = lines[bottom + 1:] if bottom else others  # 테두리가 없는 터미널도 있다
        if (any(_DIALOG_HEAD_RE.match(line) for line in tail)
                or _tui_pane_shows_choice_menu("\n".join(tail)) or _tui_is_card(tail)):
            return "dialog", ""
        first, rest = _COMPOSE_ROW_RE.match(lines[top]).group(1) or "", lines[top + 1:bottom]
    first = _COMPOSE_STOP_HINT_RE.sub("", first).strip()
    if first.lower().startswith(_DIALOG_HINTS):
        return "dialog", ""
    if ((first.lower().startswith(("add a follow-up", "plan, search")) or box and first == "Build anything")
            and not (ours and _squash(first) in ours)):
        return "composer", ""
    return "composer", "\n".join([first, *(line.strip() for line in rest)]).strip()


def _tui_dialog_open(screen):
    """지금 키를 넣으면 창에 닿는가. 모르는 화면은 붙인 글이 사라진 적이 있을 때만 창으로 본다."""
    if not SUBMIT_SCREEN_GUARD:
        return _tui_pane_shows_approval_overlay(screen) or _tui_pane_shows_choice_menu(screen)
    kind = _tui_submit_view(screen)[0]
    return kind == "dialog" or kind == "unknown" and bool(_TUI_HELD.get("unseen"))


def _tui_newly_drawn(screen, before, payload):
    """모르는 화면에 우리 글이 새로 그려졌는가. 창은 붙인 글을 삼키므로 나타나지 않는다."""
    now, was = (re.sub(r"[│┃❯]", "", _squash(text)) for text in (screen, before))
    needle = _squash(payload)[-_COMPOSE_TAIL:]
    return (now.count(needle) > was.count(needle)
            or len(_COMPOSE_CHIP_RE.findall(now)) > len(_COMPOSE_CHIP_RE.findall(was)))


def _tui_composer_holds(shown, payload, before=""):
    """입력칸 글(shown)이 우리가 붙인 글인가. before = 붙이기 앞에 입력칸에 있던 글."""
    row, shown, ours = _squash(shown.split("\n")[0]), _squash(shown), _squash(payload)
    if not shown or not ours or shown == _squash(before):
        return False
    if ours in shown or len(ours) >= _COMPOSE_TAIL and ours[-_COMPOSE_TAIL:] in shown:
        return True
    if len(_COMPOSE_CHIP_RE.findall(shown)) > len(_COMPOSE_CHIP_RE.findall(_squash(before))):
        return True
    return len(row) >= 8 and row in ours


def _tui_chips(shown):
    return len(_COMPOSE_CHIP_RE.findall(_squash(shown)))


def _tui_had_composer(before):
    """붙이기 앞에 입력칸이 보였는가. before = 그때의 화면. None 은 입력칸에 남은 우리 글에 이어 붙이는 때다."""
    return before is None or _tui_submit_view(before)[0] == "composer"


def _tui_block(screen, payload, pasted, *, before=None, reason="", unseen=False):
    """막힌 글을 적어 두고 TuiDialogBlocked 를 올린다."""
    same = _TUI_HELD.get("text") == payload
    tries = (int(_TUI_HELD.get("tries") or 0) if same else 0) + bool(reason)
    if tries >= _HELD_TRIES_MAX:
        _TUI_HELD.clear()
        raise RuntimeError(reason)
    if same or pasted or not _TUI_HELD:  # 앞서 막힌 글의 기록을 뒤에 막힌 글이 덮지 않는다
        pasted = max(pasted, int(_TUI_HELD.get("pasted") or 0)) if same else pasted
        chips = int(_TUI_HELD.get("chips") or 0) if before is None else _tui_chips(_tui_submit_view(before)[1])
        _TUI_HELD.clear()
        _TUI_HELD.update(text=payload, pasted=pasted, submitted=False, tries=tries, unseen=unseen, chips=chips)
    asks = _tui_pane_shows_choice_menu(screen) or re.search(r"(?m)^\W*Question \d+ of \d+", screen or "")
    raise TuiDialogBlocked(reason or f"TUI {'선택' if asks else '승인'} 대기 중 — 키 주입 금지")


def _tui_stop_if_dialog(payload, before, pasted):
    """조각을 붙이기 바로 앞. 창이 떠 있으면 막는다. 있던 입력칸이 사라진 것도 창이 그 자리에 뜬 것이다."""
    had = _tui_had_composer(before)
    for attempt in range(_COMPOSE_GONE_TRIES):
        if attempt:
            time.sleep(0.1)  # 화면을 다시 그리는 한 장면일 수 있다
        screen = _tui_capture_pane()
        kind = _tui_submit_view(screen, payload)[0]
        if kind == "dialog":
            _tui_block(screen, payload, pasted, before=before)
        if not (had and kind == "unknown"):  # composer gone
            return
    _tui_block(screen, payload, pasted, before=before, unseen=True)


def _tui_wait_text_in_composer(payload, before, pasted):
    """첫 제출키 앞. 붙인 글이 입력칸에 보일 때까지 3초 안에서 기다린다. 창이 뜨면 바로 막는다."""
    was, had = _tui_submit_view(before, payload)[1], _tui_had_composer(before)
    screen = kind = shown = ""
    for attempt in range(_COMPOSE_WAIT_TRIES):
        if attempt:
            time.sleep(0.1)
        screen = _tui_capture_pane()
        kind, shown = _tui_submit_view(screen, payload)
        if kind == "blank" or kind == "composer" and _tui_composer_holds(shown, payload, was):
            return
        if kind == "unknown" and not had and _tui_newly_drawn(screen, before, payload):
            return
        if kind == "dialog":
            _tui_block(screen, payload, pasted, before=before)
    if kind == "unknown":
        _tui_block(screen, payload, pasted, before=before, unseen=True)
    if _tui_composer_holds(shown, payload) or not shown and screen == before:
        # 붙이기 전부터 같은 글이 있었거나, 빈 입력칸 화면이 한 글자도 안 바뀌었다. 창은 없으므로 전처럼 한 번 친다.
        print(f"{LOG_KEY} 붙인 글이 새로 보이지 않는다 — 제출키를 한 번만 친다", file=sys.stderr)
        return
    _tui_block(screen, payload, pasted, before=before, reason="붙인 글이 입력칸에 보이지 않아 제출하지 않았습니다")


def _tui_held_chunks(chunks, shown):
    """막힌 글의 조각이 입력칸(shown)에 몇 개 남았는가. 0 = 없다. None = 남았지만 몇 개인지 모른다."""
    pasted = min(int(_TUI_HELD.get("pasted") or 0), len(chunks))
    tails = [_squash("".join(chunks[:count]))[-_COMPOSE_TAIL:] in _squash(shown) for count in range(1, pasted + 1)]
    if not pasted or tails[-1]:
        return pasted
    chips = _tui_chips(shown) - int(_TUI_HELD.get("chips") or 0)
    # 접힌 글은 [Pasted …] 표시로만 보인다.
    if chips > 0:  # folded
        return pasted if pasted == 1 or chips == pasted else None
    if pasted > 1 and tails[-2]:  # 마지막 조각은 창이 삼켰다
        return pasted - 1
    return None if pasted > 1 and shown else 0


def _tui_resume_chunk(payload, chunks, screen):
    """막혔던 글을 몇 번째 조각부터 붙이면 되는가. 입력칸에 남은 조각은 다시 붙이지 않는다."""
    held = str(_TUI_HELD.get("text") or "")
    shown = _tui_submit_view(screen, held)[1]
    if held != payload:
        if _tui_held_chunks(list(_tui_paste_chunks(held)), shown) != 0:
            if not _tui_is_native_slash_prompt(held):
                raise RuntimeError("앞서 막힌 글이 입력칸에 남아 있습니다")
            _tui_erase_compose(len(held))
        _TUI_HELD.clear()
        return 0
    count = _tui_held_chunks(chunks, shown)
    if count is None:
        _TUI_HELD.clear()
        raise RuntimeError("막힌 글이 입력칸에 일부만 남아 있습니다. 커서 창을 확인해 주세요")
    _TUI_HELD["pasted"] = count
    return count


def _tui_dialog_mark(screen):
    """같은 창인지 견줄 글. 질문 창은 질문을 넘기거나 보기를 골라도 같은 창이다."""
    rows = [line.strip() for line in (screen or "").splitlines() if line.strip()]
    head = next((i for i in range(len(rows) - 1, -1, -1) if _DIALOG_HEAD_RE.match(rows[i])), None)
    if head is None:
        return _tui_choice_signature(screen) or "unknown"
    top = next((i for i in range(head - 1, -1, -1) if re.match(r"^┌?─{10,}", rows[i])), max(0, head - 4))
    return "\n".join(rows[top:head]) + ("" if "Question" in rows[head] else rows[head])


def _tell_dialog_first():
    """「창에 먼저 답해 주세요」. 같은 창에는 한 번만 보낸다."""
    try:
        screen = _tui_capture_pane()
        if not _tui_dialog_open(screen):
            return
        mark = _tui_dialog_mark(screen)
        if _DIALOG_TOLD.get("mark") == mark:
            return
        _DIALOG_TOLD["mark"] = mark
        deliver_mesh_event("report", HELD_BY_PROMPT_NOTICE.get(LANGUAGE.code) or HELD_BY_PROMPT_NOTICE["en"])
    except Exception as exc:  # noqa: BLE001 — 안내를 못 보내도 글은 기다린다
        print(f"{LOG_KEY} 창 먼저 안내 실패: {type(exc).__name__}", file=sys.stderr)


def _hold_until_dialog_closes(done):
    """창이 닫히거나 done() 이 참일 때까지 기다린다. 창을 다시 그리는 한 장면은 닫힌 것으로 보지 않는다."""
    print(f"{LOG_KEY} 커서 창이 떠 있음 — 글이 기다린다", file=sys.stderr)
    misses = 0
    while misses < 2:
        time.sleep(_DIALOG_HOLD_POLL_SEC)
        if done() or not tui_session_alive():
            break
        misses = 0 if _tui_dialog_open(_tui_capture_pane()) else misses + 1
    _DIALOG_TOLD.clear()


def _tui_settle_submit(text, path):
    """제출키를 친 직후 창이 떠서 들어갔는지 모르는 글. 창이 닫힌 뒤에도 입력칸에 남아 있으면 그때 한 번 낸다."""
    payload = (text or "").rstrip("\n")
    if _TUI_HELD.get("text") != payload or not _TUI_HELD.get("submitted"):
        return
    _hold_until_dialog_closes(lambda: _tui_submit_took(path, text))
    with composer_lock():
        kind, shown = _tui_submit_view(_tui_capture_pane(), payload)
        if kind == "composer" and _tui_composer_holds(shown, payload) and not _tui_submit_took(path, text):
            _tui_send_submit_key()
        _TUI_HELD.clear()


def _tui_prompt_visible_in_pane(screen, prompt):
    """입력칸(→ 줄)에 prompt 가 남아 있으면 True.

    제출된 질문은 pane 대화에도 그대로 보인다. 화면 전체에서 찾으면
    제출 성공+jsonl 지연을 stuck 으로 오탐하고 Enter 재발사·에러토스트가 난다
    (TOAST-H-1647 live).
    """
    needle = (prompt or "").strip()
    if not needle or not screen:
        return False
    snippet = needle.splitlines()[0].strip()[:80]
    if not snippet:
        return False
    for line in reversed(screen.splitlines()):
        stripped = line.strip()
        if stripped.startswith("→") or stripped.startswith("->"):
            return snippet in stripped
    return False


def _tui_prompt_queued_in_followups(screen, prompt):
    """붙여넣은 글이 Cursor follow-ups 박스의 ○ 항목으로 잡혀 있으면 True.

    턴이 도는 중 Enter 로 제출한 글은 일기장 user 행이 되지 않고
    ┌─ follow-ups ─┐ 박스 안 `○ <첫 줄>` 로 큐에 선다 (2026-09-04 11:5x 실측).
    이 상태를 실패로 읽으면 잡이 큐로 되돌아가 같은 글을 두 번 붙인다
    (사용자 같은 사진 3번 도착). 박스는 폭에 맞춰 잘리므로 첫 줄 머리만 본다.
    """
    needle = (prompt or "").strip()
    if not needle or not screen:
        return False
    head = needle.splitlines()[0].strip()
    snippet = head[:24].rstrip()
    if len(snippet) < 4:
        return False
    for line in screen.splitlines():
        stripped = line.strip().lstrip("│").strip()
        if stripped.startswith("○") and snippet in stripped:
            return True
    return False


def _tui_submit_took(path, prompt):
    """붙여넣은 글이 일기장 user 행으로 남았으면 제출된 것이다.

    pane 의 Running/Waiting 은 이미 도는 턴에서도 켜져 있어 확인 신호로
    쓰지 않는다 (ENTER-TRACE-1537: follow-up 큐에만 쌓인 채 Running).
    """
    needle = (prompt or "").strip()
    if not needle:
        return False
    live = newest_transcript_path() or path
    seen = set()
    for candidate in (live, path):
        if not candidate:
            continue
        key = str(candidate)
        if key in seen:
            continue
        seen.add(key)
        if _transcript_has_pasted_user(candidate, needle):
            return True
    # /clear 직후 newest 는 옛 일기장이거나 None 이다. 새 일기장에만 질문이 있으면
    # 여기까지는 제출로 못 본다 (T-261007-021, macOS 노드 19:27 hi).
    picked = _pick_active_transcript_path(path, needle)
    if picked and str(picked) not in seen and _transcript_has_pasted_user(picked, needle):
        return True
    return False


def _tui_wait_submit_took(path, prompt, budget):
    deadline = time.time() + max(0.0, float(budget or 0.0))
    while True:
        if _tui_submit_took(path, prompt):
            return True
        screen = _tui_capture_pane()
        started = _tui_repl_shows_turn_started(screen)
        leftover = _tui_prompt_visible_in_pane(screen, prompt)
        if started and leftover and (
            _tui_pane_shows_steer_overlay(screen) or _tui_is_reset_prompt(prompt)
        ):
            leftover_blocks = True
        else:
            leftover_blocks = False
        if started and not leftover_blocks:
            return True
        if time.time() >= deadline:
            return False
        time.sleep(min(max(TUI_POLL_INTERVAL, 0.01), 0.15))


def _tui_late_submit_landed(path, prompt):
    """유예 한 번. 입력칸에 글이 있어도 제출 근거가 생기면 True.

    승인·선택 화면과 steer+Waiting 잔류는 제출이 아니다. 그 경우는 기존 에러를 유지한다.
    """
    if _tui_submit_took(path, prompt):
        return True
    screen = _tui_capture_pane()
    if _tui_pane_shows_approval_overlay(screen) or _tui_pane_shows_choice_menu(screen):
        return False
    stuck = _tui_prompt_visible_in_pane(screen, prompt)
    overlay = _tui_pane_shows_steer_overlay(screen)
    if not stuck and _tui_prompt_queued_in_followups(screen, prompt):
        return True
    started = _tui_repl_shows_turn_started(screen)
    if started and stuck and (overlay or _tui_is_reset_prompt(prompt)):
        return False
    if started or (not stuck and not overlay):
        return True
    return False


def _tui_wait_late_submit(path, prompt, budget):
    deadline = time.time() + max(0.0, float(budget or 0.0))
    while True:
        if _tui_late_submit_landed(path, prompt):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(min(max(TUI_POLL_INTERVAL, 0.01), 0.15))


def _tui_confirm_submit(prompt, path=None):
    """paste 직후 턴이 시작됐는지 보고, 안 됐으면 조건에 따라 복구한다.

    #2100 이 Enter 재발사만 넣었는데, 첫 Enter 가 follow-up/steer 오버레이를
    열면 같은 Enter 재발사는 또 먹힌다 (macOS 노드 live post-#2100). prompt 가
    compose/overlay 에 남아 있고 user 행이 없을 때만 Escape→Enter. 일기장만
    느리면 키를 더 쏘지 않고 기다린다. Waiting 크롬이면 키 금지 (T-260901-032).
    jsonl 침묵이어도 Waiting 이면 제출된 것으로 본다 (그록 T-260830-052).
    compose/overlay 잔류가 없는데 jsonl 이 늦으면 RuntimeError(에러토스트) 를
    올리지 않는다 — wait_for_final/harvest 가 답을 배달한다
    (Hermes/Vulcan 16:30-16:35).
    입력칸에 글이 남아 보여도 유예 안에 일기장 user 행이 생기면 실패로 자르지
    않는다 (T-261007-021). 유예 뒤에도 없으면 기존 에러를 올린다.
    """
    if not TUI_SUBMIT_CONFIRM:
        return
    watch = path or newest_transcript_path()
    if _tui_wait_submit_took(watch, prompt, TUI_SUBMIT_CONFIRM_WAIT):
        return
    retries = max(0, int(TUI_SUBMIT_RETRY or 0))
    for attempt in range(1, retries + 1):
        if _tui_submit_took(watch, prompt):
            return
        screen = _tui_capture_pane()
        stuck = _tui_prompt_visible_in_pane(screen, prompt)
        if not stuck and _tui_prompt_queued_in_followups(screen, prompt):
            print(
                f"{LOG_KEY} follow-up 큐에 들어갔다 — 제출된 것으로 본다 ({attempt}/{retries})",
                file=sys.stderr,
            )
            return
        overlay = _tui_pane_shows_steer_overlay(screen)
        approval = _tui_pane_shows_approval_overlay(screen)
        choice = _tui_pane_shows_choice_menu(screen)
        skip = _tui_layout_skip_keys(screen)
        placeholder = _tui_compose_is_placeholder(screen)
        native_slash = _tui_is_native_slash_prompt(prompt)
        dialog = SUBMIT_SCREEN_GUARD and _tui_submit_view(screen, prompt)[0] == "dialog"  # submit retry
        if approval or choice or dialog:
            kind = "Approval" if approval else "선택" if choice else "허가·질문"
            print(
                f"{LOG_KEY} {kind} 오버레이 — 키 생략 ({attempt}/{retries})",
                file=sys.stderr,
            )
        elif native_slash and not placeholder:
            # T-260901-051: 팔레트에 Start a new chat 과 /session-clear 가
            # 같이 있으면 Esc 로 접지 말고 TUI 슬래시를 Enter 로 확정.
            print(
                f"{LOG_KEY} TUI 슬래시 제출키 ({attempt}/{retries})",
                file=sys.stderr,
            )
            _tui_send_submit_key()  # slash-enter
        elif skip and overlay:
            # Waiting+steer 직후 Esc 는 레이아웃 루프를 키운다 (T-260901-032).
            print(
                f"{LOG_KEY} Waiting 크롬 — 키 생략 ({attempt}/{retries})",
                file=sys.stderr,
            )
        elif skip and not (stuck and not placeholder):
            # leftover 가 우리 붙여넣기면 제출이 먼저다 (T-260901-044 / 18:25).
            print(
                f"{LOG_KEY} Waiting 크롬 — 키 생략 ({attempt}/{retries})",
                file=sys.stderr,
            )
        elif stuck and overlay:
            print(
                f"{LOG_KEY} steer 오버레이 닫고 재제출 ({attempt}/{retries})",
                file=sys.stderr,
            )
            _tmux("send-keys", "-t", TMUX_PANE, "Escape")
            time.sleep(TUI_SUBMIT_DELAY)
            _tui_send_submit_key()
        elif stuck:
            # leftover compose. turn-started wait 가 이미 일기장 지연을 걸렀다.
            print(f"{LOG_KEY} 제출키 재발사 ({attempt}/{retries})", file=sys.stderr)
            _tui_send_submit_key()
        else:
            print(
                f"{LOG_KEY} 일기장 대기 (compose/overlay 잔류 없음) ({attempt}/{retries})",
                file=sys.stderr,
            )
        time.sleep(TUI_SUBMIT_DELAY)
        watch = newest_transcript_path() or watch
        if _tui_wait_submit_took(watch, prompt, TUI_SUBMIT_CONFIRM_WAIT):
            return
    watch = newest_transcript_path() or watch
    if _tui_submit_took(watch, prompt):
        return
    screen = _tui_capture_pane()
    stuck = _tui_prompt_visible_in_pane(screen, prompt)
    overlay = _tui_pane_shows_steer_overlay(screen)
    approval = _tui_pane_shows_approval_overlay(screen)
    choice = _tui_pane_shows_choice_menu(screen)
    started = _tui_repl_shows_turn_started(screen)
    if approval or choice or SUBMIT_SCREEN_GUARD and _tui_submit_view(screen, prompt)[0] == "dialog":
        # 제출키는 이미 쳤다. 들어갔는지는 창이 닫힌 뒤에 본다(_tui_settle_submit).
        _TUI_HELD.clear()
        _TUI_HELD.update(text=prompt, pasted=len(list(_tui_paste_chunks(prompt))), submitted=True)
        raise TuiDialogBlocked(f"TUI {'선택' if choice else '승인'} 대기 중 — 키 주입 금지", submitted=True)
    if not stuck and _tui_prompt_queued_in_followups(screen, prompt):
        # 큐에 선 글은 지금 턴이 끝나면 TUI 가 스스로 돌린다. 실패가 아니다.
        print(
            f"{LOG_KEY} follow-up 큐에 들어갔다 — 제출된 것으로 본다",
            file=sys.stderr,
        )
        return
    if started and not (stuck and overlay):
        print(
            f"{LOG_KEY} 일기장 침묵이지만 창은 돌아가는 중 — 제출된 것으로 본다",
            file=sys.stderr,
        )
        return
    if not stuck and not overlay:
        # Live Hermes/Vulcan post-#2101: 첫 Enter 로 compose 는 비었고 jsonl 만 늦다.
        # 여기서 RuntimeError 를 내면 폰에 에러토스트가 먼저 가고, harvest 답이 뒤에 온다.
        print(
            f"{LOG_KEY} 일기장 침묵이지만 입력칸은 비었다 — 제출된 것으로 본다",
            file=sys.stderr,
        )
        return
    if _tui_wait_late_submit(watch, prompt, TUI_LATE_SUBMIT_GRACE):
        print(
            f"{LOG_KEY} 입력칸에 글이 보여도 제출이 확인됐다 — 실패로 보지 않는다",
            file=sys.stderr,
        )
        return
    raise RuntimeError("붙여넣기는 됐는데 제출이 안 됐다 — 입력칸에 글이 남아 있다")


def slash_token(text):
    """텔레그램 한 줄 슬래시 명령 토큰. clb/grok slash_token 과 같은 계약."""
    stripped = (text or "").strip()
    if "\n" in stripped or not stripped.startswith("/"):
        return ""
    return stripped.split(maxsplit=1)[0].split("@", 1)[0].lower()


def is_context_command(text):
    return slash_token(text) == "/context"


def _tui_capture_pane():
    proc = _tmux("capture-pane", "-p", "-t", TMUX_PANE, "-S", "-40")
    if proc.returncode != 0:
        return ""
    return proc.stdout or ""


def _format_context_percent(value):
    text = f"{float(value):.1f}"
    if text.endswith(".0"):
        return text[:-2]
    return text


def _tui_context_line_is_free(line):
    """Free space / 빈칸 / 100-used. intern 63.2% 를 used 로 읽으면 RED."""
    low = (line or "").lower()
    if "free space" in low or "free-space" in low:
        return True
    if "unused" in low or "remaining" in low:
        return True
    if "빈칸" in (line or "") or "여유" in (line or ""):
        return True
    if re.search(r"\bfree\b", low) and "%" in (line or ""):
        return True
    return False


def parse_tui_context_percent(screen):
    """상태줄 used % / intern `73.6K/200K`. Free space 63.2 는 used 가 아니다."""
    if not screen:
        return None
    lines = [ln for ln in reversed(screen.splitlines()) if not _tui_context_line_is_free(ln)]
    for line in lines:
        match = TUI_CONTEXT_USED_RE.search(line)
        if match:
            return match.group(1)
    for line in lines:
        match = TUI_CONTEXT_STATUS_RE.search(line)
        if match:
            return match.group(1)
    for line in lines:
        match = TUI_CONTEXT_TOKENS_RE.search(line)
        if match:
            used = float(match.group(1))
            total = float(match.group(2))
            if total > 0:
                return _format_context_percent(used / total * 100)
    for line in lines:
        match = TUI_CONTEXT_PERCENT_RE.search(line)
        if match:
            return match.group(1)
    return _parse_wrapped_context_percent(screen)


# 좁은 pane(≤60col) 에서 상태줄이 두 줄로 접힌다:
#   "  Cursor Grok   · 87.9· 60 files     Run Everything"
#   "  4.6 High        %     edited"
# 숫자와 % 가 다른 줄에 떨어져 위 정규식이 전부 None → 컨텍스트 가드가 침묵한다 (T-260906-011 후속).
TUI_CONTEXT_WRAPPED_NUM_RE = re.compile(r"·\s*(\d+(?:\.\d+)?)\s*·")
TUI_CONTEXT_WRAPPED_PCT_RE = re.compile(r"(?:^|\s)%(?:\s|$)")


def _parse_wrapped_context_percent(screen):
    rows = (screen or "").splitlines()
    for idx in range(len(rows) - 1, 0, -1):
        line, prev = rows[idx], rows[idx - 1]
        if not TUI_CONTEXT_WRAPPED_PCT_RE.search(line):
            continue
        if _tui_context_line_is_free(prev) or _tui_context_line_is_free(line):
            continue
        match = TUI_CONTEXT_WRAPPED_NUM_RE.search(prev)
        if match:
            return match.group(1)
    return None


def awaiting_human_path():
    return os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.awaiting-human")


def set_awaiting_human():
    path = awaiting_human_path()
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(f"{time.time()}\n")


def clear_awaiting_human():
    try:
        os.remove(awaiting_human_path())
    except FileNotFoundError:
        pass


def is_awaiting_human():
    return os.path.isfile(awaiting_human_path())


def drain_pending_jobs():
    dropped = 0
    while True:
        try:
            JOBS.get_nowait()
        except queue.Empty:
            break
        try:
            JOBS.task_done()
        except ValueError:
            pass
        dropped += 1
    # 버린 글의 기록이 새 글을 막지 않게 한다.
    _TUI_HELD.clear()  # drained
    return dropped


def forget_suggested_replies():
    _write_suggested_store({})


def transcript_is_aborted_only(rows):
    """turn_ended aborted 만 남은 옛 일기장. /clear 직후 mtime 최상위면 회수가 0이 된다."""
    if not rows:
        return False
    for row in rows:
        if row.get("role") in {"user", "assistant"}:
            return False
        if row.get("type") == "turn_ended" and row.get("status") != "aborted":
            return False
    return any(row.get("type") == "turn_ended" for row in rows)


def _transcript_has_pasted_user(path, pasted_text):
    token = (pasted_text or "").strip()
    if not token or not path:
        return False
    for row in reversed(read_transcript_rows(path)):
        if row.get("role") != "user":
            continue
        q = user_query_text(row) or "\n".join(_content_texts(row)).strip()
        return token in q or q == token
    return False


def _job_started_at():
    """inflight/job 시각. 없으면 지금 — 옛 mtime 일기장을 토큰 매칭에서 빼기 위해."""
    job = _tui_inflight_load()
    if job:
        for key in ("started_at", "ts", "job_started_at"):
            try:
                val = float(job.get(key) or 0)
            except (TypeError, ValueError):
                val = 0.0
            if val > 0:
                return val
    try:
        started = float(_HEALTH.get("last_job_started_at") or 0)
    except (TypeError, ValueError):
        started = 0.0
    if started > 0:
        return started
    return time.time()


def _transcript_mtime_fresh_for_job(path, started_at=None, slack=None):
    slack = TRANSCRIPT_PICK_MTIME_SLACK_SEC if slack is None else float(slack)
    started = _job_started_at() if started_at is None else float(started_at)
    try:
        mtime = Path(path).stat().st_mtime
    except OSError:
        return False
    return mtime >= (started - slack)


def _stale_token_transcript(path, token, started_at, rows=None):
    """같은 질문이 마지막 user 여도 job 시작 전 mtime 이면 오선택 후보다."""
    if not token or not path:
        return False
    if _transcript_mtime_fresh_for_job(path, started_at):
        return False
    if rows is None:
        return _transcript_has_pasted_user(path, token)
    for row in reversed(rows):
        if row.get("role") != "user":
            continue
        q = user_query_text(row) or "\n".join(_content_texts(row)).strip()
        return token in q or q == token
    return False


def _pick_active_transcript_path(prior_path=None, pasted_text=None):
    """한 번 스캔 — paste 직후 mtime-only newest 가 옛 일기장일 수 있다."""
    paths = list_transcript_paths()
    owned = _pane_owned_chat_ids()
    if owned is not None:
        paths = [p for p in paths if _transcript_session_id(p) in owned]
    if not paths:
        return None
    token = (pasted_text or "").strip()
    started = _job_started_at()

    def usable(path, rows=None):
        rows = read_transcript_rows(path) if rows is None else rows
        if transcript_is_aborted_only(rows):
            return False
        return not _stale_token_transcript(path, token, started, rows)

    if token:
        for path in reversed(paths):
            rows = read_transcript_rows(path)
            if not usable(path, rows):
                continue
            if _transcript_has_pasted_user(path, token):
                return path
    # 붙여넣은 글이 아직 어디에도 없으면 방금 붙여넣은 TUI 일기장(prior)을 지킨다.
    # mtime 최신이 다른 세션 일기장이면 그쪽으로 튀어 영영 '침묵'으로 보인다.
    # 토큰이 옛 일기장에만 있으면 그쪽으로 떨어지지 않는다 (T-260905-005).
    if prior_path:
        prior = Path(prior_path)
        if prior in paths and usable(prior):
            return prior
    for path in reversed(paths):
        if usable(path):
            return path
    return paths[-1]


def resolve_active_transcript_path(prior_path=None, pasted_text=None, deadline=None):
    """Paste 직후 live jsonl 이 늦게 생기면 pin≠live race 로 job 이 stuck 된다."""
    token = (pasted_text or "").strip()
    end = time.time() + TUI_PASTE_RESOLVE_SEC if deadline is None else float(deadline)
    while time.time() < end:
        path = _pick_active_transcript_path(prior_path, pasted_text)
        if path and token and _transcript_has_pasted_user(path, token):
            return path
        if path and prior_path and str(path) != str(prior_path):
            if not token or _transcript_has_pasted_user(path, token):
                return path
        time.sleep(TUI_POLL_INTERVAL)
    return _pick_active_transcript_path(prior_path, pasted_text)


def reset_cursor_harvest_state():
    """/clear 뒤 옛 pin(hello 전 세션)이 새 일기장 회수를 막지 않게 커서를 비운다."""
    rec = load_cursor_state()
    if rec:
        _tui_json_save(CURSOR_FILE + ".history", {
            "handled_paths": rec.get("handled_paths", {}),
            "telegram_prompts": rec.get("telegram_prompts", []),
            "mirrored_prompts": rec.get("mirrored_prompts", []),
        })
    try:
        os.remove(CURSOR_FILE)
    except FileNotFoundError:
        pass


def _tui_json_load(path):
    try:
        return json.loads(_read(path) or "{}")
    except json.JSONDecodeError:
        return {}


def _tui_json_save(path, rec):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(rec, fh, ensure_ascii=False)
    os.replace(tmp, path)


def _tui_inflight_load():
    return _tui_json_load(TUI_INFLIGHT_FILE)


def _tui_inflight_write(payload):
    rec = dict(payload or {})
    rec["ts"] = time.time()
    _tui_json_save(TUI_INFLIGHT_FILE, rec)


def _tui_inflight_clear():
    try:
        os.unlink(TUI_INFLIGHT_FILE)
    except FileNotFoundError:
        pass


def _inflight_payload(path, baseline, source, text, *, prior_path=None, started_at=None):
    preview = (text or "").strip().splitlines()[0][:80] if text else ""
    payload = {
        "path": str(path or ""),
        "baseline": int(baseline or 0),
        "source": source or "telegram",
        "text": text or "",
        "preview": preview,
        "started_at": float(started_at if started_at is not None else time.time()),
    }
    if prior_path:
        payload["prior_path"] = str(prior_path)
    return payload


def _mesh_delivery_sent(result):
    if not isinstance(result, dict):
        return False
    r = str(result.get("result") or "")
    if r in {"sent", "dry_run", "skipped_duplicate"}:
        return True
    for item in result.get("deliveries") or []:
        if isinstance(item, dict) and str(item.get("result") or "") == "sent":
            return True
    return False


def _receipt_covers(rec, answer, index):
    """delivered 영수증이 이 턴의 답인가. 같은 글이라도 다른 턴이면 아니다 (T-261008-007)."""
    if not answer or answer != str(rec.get("delivered_final") or ""):
        return False
    receipt_index = rec.get("delivered_index")
    if receipt_index is None or index is None:
        return True
    try:
        return int(receipt_index) == int(index)
    except (TypeError, ValueError):
        return True


def _answer_turn_index(path, answer):
    """답이 일기장의 몇 번째 턴인가 — 같은 글이 여럿이면 가장 최근 턴."""
    texts = assistant_final_texts(read_transcript_rows(path)) if path else []
    for index in range(len(texts) - 1, -1, -1):
        if texts[index] == answer:
            return index
    return None


def _final_scope(path, index):
    return f"{path}#{index}" if path and index is not None else None


def _answer_already_delivered(path, answer):
    if not path or not answer:
        return False
    rec = load_cursor_state(path)
    # transcript cursor는 "읽은 위치"일 뿐 Telegram 착탄 영수증이 아니다.
    # 재시작 직전 cursor만 전진한 경우 last_final/finals_sent를 신뢰하면 답이 유실된다.
    return _receipt_covers(rec, answer, _answer_turn_index(path, answer))


def _deliver_job_outcome(path, answer, gen, *, inflight_recovery=False):
    """process_job / inflight 회수 공용. True = 배달됐거나 이미 보낸 상태."""
    if not path:
        return False
    if inflight_recovery and _answer_already_delivered(path, answer):
        return True
    sent = harvest_orphaned_finals(path)
    if sent:
        return True
    if gen is not None and gen != _HARVEST_GEN:
        return False
    if not answer:
        return False
    if _answer_already_delivered(path, answer):
        return True
    index = _answer_turn_index(path, answer)
    with _HARVEST_LOCK:
        if not _drain_cursor_public_progress(path, read_transcript_rows(path), final_index=index):
            return False
    delivered = _mesh_delivery_sent(
        deliver_cursor_answer(answer, final_scope=_final_scope(path, index))
    )
    if delivered:
        rows = read_transcript_rows(path)
        save_cursor(
            path,
            len(rows),
            last_final=answer,
            finals_sent=len(assistant_final_pairs(rows)),
            delivered_final=answer,
            delivered_index=index,
        )
    return delivered


def _cub_wait_inflight_if_any():
    """기동 직후: 죽기 전 붙여넣은 턴의 답이 아직 안 왔으면 기다린다. 붙여넣기는 안 한다."""
    job = _tui_inflight_load()
    if not job:
        return None
    path_s = str(job.get("path") or "")
    if not path_s:
        _tui_inflight_clear()
        return None
    path = Path(path_s)
    if not path.is_file():
        _tui_inflight_clear()
        return None
    if not tui_session_alive():
        return {"job": job, "path": path, "answer": "", "gen": _HARVEST_GEN}
    try:
        baseline = int(job.get("baseline") or 0)
    except (TypeError, ValueError):
        return {"job": job, "path": path, "answer": "", "gen": _HARVEST_GEN}
    prior_s = str(job.get("prior_path") or job.get("path") or "")
    prior_path = Path(prior_s) if prior_s else None
    text = str(job.get("text") or "")
    deadline = time.time() + TUI_WAIT_SEC
    gen = _HARVEST_GEN
    answer, path = wait_for_final(
        path,
        baseline,
        deadline,
        gen=gen,
        pasted_text=text,
        prior_path=prior_path,
    )
    return {"job": job, "path": path, "answer": answer, "gen": gen}


def recover_inflight_on_startup():
    """Grok T-260823-051 cursor port — restart 뒤 in-flight wait 를 이어 받아 배달한다."""
    if not _tui_inflight_load():
        return
    print(f"{LOG_KEY} inflight 회수 시작", flush=True)
    _TUI_JOB_ACTIVE.set()
    delivered = False
    try:
        waited = _cub_wait_inflight_if_any()
        if not waited:
            return
        path = waited.get("path")
        answer = str(waited.get("answer") or "")
        gen = waited.get("gen")
        job = waited.get("job") or {}
        if path:
            try:
                bind_cursor_if_needed(path, int(job.get("baseline") or 0))
            except (TypeError, ValueError):
                bind_cursor_if_needed(path, None)
        delivered = _deliver_job_outcome(path, answer, gen, inflight_recovery=True)
        if delivered:
            print(f"{LOG_KEY} inflight 회수 1건", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} inflight 회수 실패: {exc}", file=sys.stderr)
    finally:
        _TUI_JOB_ACTIVE.clear()
        if delivered:
            _tui_inflight_clear()


def notify_tui_cleared():
    deliver_mesh_event("final", tr(TUI_CLEAR_CONFIRM))


def _tui_context_result_overlay(screen):
    """TUI /context 결과 패널. 슬래시 팔레트와 다르다 — 읽은 뒤 Esc 로 닫는다."""
    text = screen or ""
    if "Esc to close" in text:
        return True
    return "Context •" in text


def handle_context_command(source="telegram"):
    """텔레그램 /context — TUI 에 `/context`+Enter 를 친 뒤 상태줄 % 를 한 줄 회신.

    숫자 % 가 있으면 그 값. 0·빈 세션·No context usage yet 는 0% 다.
    「못 읽음」「안 보임」·mesh error 로 바꾸지 않는다 (AMEND T-260901-053).
    """
    del source  # 회신 경로는 mesh 고정
    if not tui_session_alive():
        deliver_mesh_event("error", tui_dead_message())
        return
    try:
        _tui_paste("/context", interrupt=False)
    except Exception as exc:  # noqa: BLE001
        deliver_mesh_event("error", tr('커서 /context 주입 실패: {v0}', v0=exc))
        return
    screen = _tui_capture_pane()
    pct = parse_tui_context_percent(screen)
    for _ in range(2):
        if pct is not None or _tui_context_result_overlay(screen):
            break
        # Waiting/slash overlays may hide the footer for two frames (T-260901-035).
        time.sleep(min(max(TUI_SUBMIT_DELAY, 0.05), 0.2))
        screen = _tui_capture_pane()
        pct = parse_tui_context_percent(screen)
    if _tui_context_result_overlay(screen) and not (
            SUBMIT_SCREEN_GUARD and _tui_submit_view(_tui_capture_pane())[0] == "dialog"):
        _tmux("send-keys", "-t", TMUX_PANE, "Escape")
        time.sleep(TUI_SUBMIT_DELAY)
        screen = _tui_capture_pane()
        after_esc = parse_tui_context_percent(screen)
        if after_esc is not None:
            pct = after_esc
    pct = pct if pct is not None else "0"
    deliver_mesh_event("final", tr('Context: {v0}% used', v0=pct))


def composer_lock_path():
    """fleet_dispatch 가 cursor 엔진에 쓰는 기존 composer flock 파일."""
    override = os.environ.get("CUB_COMPOSER_LOCK")
    if override:
        return Path(override).expanduser()
    return Path(STATE_DIR) / "cursor-composer.lock"


@contextmanager
def composer_lock(*, blocking=True):
    """같은 프로세스 재진입은 통과. 다른 writer 와는 flock 으로 직렬화."""
    if getattr(_COMPOSER_LOCK_HELD, "held", False):
        yield
        return
    path = composer_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        _COMPOSER_LOCK_HELD.held = True
        try:
            yield
        finally:
            _COMPOSER_LOCK_HELD.held = False
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _context_guard_inflight_active():
    try:
        job = json.loads(Path(TUI_INFLIGHT_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError, UnicodeError):
        return True
    if not isinstance(job, dict):
        return True
    if not job:
        return False
    return bool(job.get("path") or job.get("text") or job.get("preview") or job.get("source"))


def _context_guard_rows_unfinished(rows):
    """명시 turn 종료가 없으면 미완료·불명. harvest 의 tail_is_busy 와 다르다.

    tail_is_busy 는 assistant 텍스트면 끝난 것으로 본다. 가드는 turn_ended 가
    있어야 idle 로 확정한다. 중간 텍스트·tool_use·user 대기는 모두 보류.
    """
    if not rows:
        return True
    for last in reversed(rows):
        if last.get("type") == "turn_ended":
            return last.get("status") != "success"
        if last.get("role") in {"assistant", "user"}:
            return True  # assistant text without turn_ended is unknown
    return True


def _context_guard_mtime_newest_transcript():
    """harvest pin 을 무시하고 mtime 최신 jsonl. newest_transcript_path 는 bound 를 선호한다."""
    paths = list_transcript_paths()
    return paths[-1] if paths else None


def _context_guard_fleet_context_dir():
    override = os.environ.get("CUB_FLEET_CONTEXT_DIR")
    if override:
        return Path(override).expanduser()
    return Path(STATE_DIR) / "dispatch-context"


def _context_guard_fleet_blocks_clear():
    """The fleet carrier persists submitting/submitted before releasing flock.

    That existing record bridges the gap before Cursor renders the new turn.
    Only a successfully ended transcript containing this submission releases it.
    """
    folder = _context_guard_fleet_context_dir()
    try:
        if not folder.exists():
            return False
        records = []
        for path in folder.glob("*.json"):
            rec = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(rec, dict):
                return True
            if rec.get("target") == {"node": NODE_KEY, "engine": "cursor"}:
                records.append((path.stat().st_mtime_ns, rec))
        if not records:
            return False
        _, rec = max(records, key=lambda item: item[0])
        task_id = str(rec.get("task_id") or "")
        if rec.get("status") != "submitted" or not re.fullmatch(r"T-\d{6}-\d{2,}", task_id):
            return True
        state = rec.get("state")
        if not isinstance(state, dict) or not isinstance(state.get("dispatched"), list):
            return True
        starts = [entry.get("at") for entry in state["dispatched"] if isinstance(entry, dict)
                  and entry.get("task_id") == task_id and entry.get("worker") == f"{NODE_KEY}:cursor"]
        if len(starts) != 1 or not isinstance(starts[0], str):
            return True
        started = datetime.datetime.fromisoformat(starts[0].replace("Z", "+00:00"))
        if started.tzinfo is None:
            return True
        # The immutable sender timestamp precedes paste. The final atomic
        # submitted rewrite may occur after a fast turn has already ended.
        submitted_ns = int(started.timestamp() * 1_000_000_000)
        marker = f"[APPROVED-FLEET task={task_id} "
        for path in reversed(list_transcript_paths()):
            before = path.stat()
            if before.st_mtime_ns < submitted_ns:
                continue
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            after = path.stat()
            if ((before.st_mtime_ns, before.st_size, before.st_ino)
                    != (after.st_mtime_ns, after.st_size, after.st_ino)):
                return True
            if any(not isinstance(row, dict) for row in rows):
                return True
            if any(row.get("role") == "user" and any(marker in text for text in _content_texts(row)) for row in rows):
                return _context_guard_rows_unfinished(rows)
        return True
    except (OSError, ValueError, UnicodeError):
        return True


def _context_guard_transcript_blocks_clear():
    """활성 일기장이 미종료·불명이거나 pin 과 live 가 갈리면 clear 금지."""
    if _context_guard_inflight_active():
        return True
    if _context_guard_fleet_blocks_clear():
        return True
    newest = _context_guard_mtime_newest_transcript()
    try:
        state = json.loads(Path(CURSOR_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        state = {}
    except (OSError, ValueError, UnicodeError):
        return True
    if not isinstance(state, dict):
        return True
    bound_s = str(state.get("path") or "")
    bound = Path(bound_s) if bound_s else None
    seen = set()
    candidates = []
    if newest:
        candidates.append(newest)
    if bound is not None:
        candidates.append(bound)
    if not candidates:
        return True
    for path in candidates:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        if not path or not Path(path).is_file():
            return True
        # Harvest tolerates partial JSONL; destructive auto-clear must not.
        try:
            before = Path(path).stat()
            rows = [json.loads(line) for line in Path(path).read_text(encoding="utf-8").splitlines()
                    if line.strip()]
            after = Path(path).stat()
            if (before.st_mtime_ns, before.st_size, before.st_ino) != (after.st_mtime_ns, after.st_size, after.st_ino):
                return True
            if any(not isinstance(row, dict) for row in rows):
                return True
        except (OSError, ValueError, UnicodeError):
            return True
        if _context_guard_rows_unfinished(rows):
            return True
    return False


def _context_guard_screen_allows_clear(screen):
    if not _tui_compose_shows_idle_placeholder(screen):
        return False
    if _tui_pane_shows_guard_busy(screen):
        return False
    if _tui_pane_shows_approval_overlay(screen) or _tui_pane_shows_model_picker(screen):
        return False
    return True


def _context_guard_footer_percent(screen):
    lines = (screen or "").splitlines()
    compose = [i for i, line in enumerate(lines) if line.lstrip().startswith("→")]
    return parse_tui_context_percent("\n".join(lines[compose[-1]:])) if compose else None


def _context_guard_ready_to_clear(screen=None):
    """락 안에서 새 capture + busy/queue/inflight/transcript 를 다시 본다. 불명이면 None."""
    if is_awaiting_human() or _TUI_RESET.is_set() or _TUI_JOB_ACTIVE.is_set():
        return None
    if _TUI_TURN_BUSY.is_set():
        return None
    if not JOBS.empty():
        return None
    if _context_guard_inflight_active():
        return None
    screen = _tui_capture_pane() if screen is None else screen
    if _TUI_JOB_ACTIVE.is_set() or _TUI_TURN_BUSY.is_set() or not JOBS.empty():
        return None
    if _context_guard_inflight_active():
        return None
    if not _context_guard_screen_allows_clear(screen):
        return None
    if _context_guard_transcript_blocks_clear():
        return None
    raw = _context_guard_footer_percent(screen)
    if raw is None:
        return None
    try:
        used = float(raw)
    except (TypeError, ValueError):
        return None
    if used < CUB_CONTEXT_CLEAR_PCT:
        return None
    if not tui_session_alive():
        return None
    return screen


def _context_guard_assert_pending_clear():
    """Recheck immediately before Enter, including retries of our own /clear."""
    screen = _tui_capture_pane()
    compose = _tui_compose_line(screen)
    owns_clear = compose == "/clear"
    if (not owns_clear or _tui_pane_shows_guard_busy(screen)
            or is_awaiting_human() or _TUI_RESET.is_set()
            or _TUI_JOB_ACTIVE.is_set() or _TUI_TURN_BUSY.is_set()
            or not JOBS.empty() or _context_guard_transcript_blocks_clear()):
        raise RuntimeError("context-guard: state changed before submit")


def _context_guard_discard_own_clear():
    """Rollback only our exact unsubmitted /clear, while the composer lock is held."""
    if not getattr(_COMPOSER_LOCK_HELD, "auto_clear", False):
        return False
    screen = _tui_capture_pane()
    compose = _tui_compose_line(screen)
    if (not compose == "/clear"
            or _TUI_JOB_ACTIVE.is_set() or not JOBS.empty()
            or _context_guard_inflight_active()
            or _tui_pane_shows_approval_overlay(screen)):
        return False
    _tmux("send-keys", "-t", TMUX_PANE, "Escape")
    time.sleep(TUI_SUBMIT_DELAY)
    screen = _tui_capture_pane()
    if _tui_compose_line(screen) != "/clear":
        return False
    _tui_erase_compose(len("/clear"))
    print(f"{LOG_KEY} cancelled unsubmitted automatic /clear", flush=True)
    return True


def handle_tui_reset(source="telegram"):
    """TUI /clear|/new — 브릿지 대기·회수·확인버튼을 먼저 비우고 Cursor 에 /clear 를 넣는다.

    슬래시 팔레트가 뜨면 Esc 로 접지 않고 TUI `/clear`(Start a new chat) 를 Enter 로 확정.
    source=context-guard (T-260906-011) 는 awaiting-human 을 세우지 않는다.
    세우면 이후 오케 directive 가 「/clear 이후 기계 주입 폐기」로 버려진다.
    기존 awaiting-human 파일도 건드리지 않는다 (clear_awaiting_human 호출 금지).
    context-guard 는 queue/inflight/harvest 를 지우기 전에 락 안 재검사로 외부 턴을 보존한다
    (T-260907-019). 사용자 명시 /clear|/new 는 기존처럼 대기잡을 비운다.
    """
    if source == "context-guard":
        if not _TUI_ADMISSION_LOCK.acquire(blocking=False):
            return False
        try:
            with composer_lock(blocking=False):
                return _handle_tui_reset_locked(source)
        except (OSError, ValueError, UnicodeError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"{LOG_KEY} context-guard skipped: {type(exc).__name__}", file=sys.stderr)
            return False
        finally:
            _TUI_ADMISSION_LOCK.release()
    with _TUI_ADMISSION_LOCK, composer_lock():
        return _handle_tui_reset_locked(source)


def _reset_journal_path():
    return os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.reset-operation.json")


def _reset_identity():
    # Bypass the normal mirror cache: reset confirmation must observe live IDs.
    _PANE_OWNED_CACHE["at"] = 0.0
    return _tmux_pane_pid(), _pane_owned_chat_ids()


def _reset_identity_wait(timeout=None, interval=None):
    """Retry live pane pid + owned chat ids while the pane is alive.

    After overnight Ctrl+C and `--resume`, lsof often misses store.db for a
    couple of seconds. Do not treat the first empty/unknown snapshot as fatal.
    Mid-reset comparisons still use a single `_reset_identity()` snapshot.
    """
    timeout = RESET_IDENTITY_RETRY_SEC if timeout is None else float(timeout)
    interval = RESET_IDENTITY_RETRY_INTERVAL if interval is None else float(interval)
    timeout = max(0.0, timeout)
    interval = max(0.05, interval)
    deadline = time.monotonic() + timeout
    attempts = max(1, int(timeout / interval) + 1)
    pid, ids = None, None
    for attempt in range(attempts):
        pid, ids = _reset_identity()
        if pid and ids:
            return pid, ids
        if not pid and not tui_session_alive():
            return pid, ids
        if pid and ids == set() and _reset_empty_session(_tui_capture_pane(), ids):
            return pid, ids
        if attempt + 1 >= attempts or time.monotonic() >= deadline:
            return pid, ids
        time.sleep(interval)
    return pid, ids


def _reset_user_error_text(exc):
    """Korean, actionable /clear|/new failure text for Telegram."""
    text = str(exc or "").strip()
    if not text:
        return RESET_IDENTITY_UNKNOWN_MSG
    if text in {tui_dead_message(), RESET_IDENTITY_UNKNOWN_MSG, RESET_IDENTITY_EMPTY_STORE_MSG}:
        return text
    if "식별 불가" in text or "세션 식별" in text:
        return RESET_IDENTITY_UNKNOWN_MSG
    if text.startswith("/clear") or text.startswith("커서"):
        return text
    return f"/clear 보류: {text}"


def _deliver_user_reset_error(exc):
    """User-initiated /clear|/new must not fail silently (mesh URLError included)."""
    body = _reset_user_error_text(exc)
    last = {}
    for attempt in range(3):
        try:
            last = deliver_mesh_event("error", body) or {}
        except Exception as send_exc:  # noqa: BLE001
            print(
                f"{LOG_KEY} reset error mesh 실패 ({attempt + 1}/3): {send_exc}",
                file=sys.stderr,
            )
            last = {}
        if _mesh_delivery_sent(last):
            return last
        if attempt < 2:
            time.sleep(0.3)
    print(f"{LOG_KEY} reset error still undelivered: {body}", file=sys.stderr)
    return last


def _reset_journal_write(record, phase, **fields):
    record.update(fields, phase=phase, updated_at=time.time())
    _tui_json_save(_reset_journal_path(), record)


def _reset_screen_safe(screen, pending=False):
    compose_ok = (_tui_compose_line(screen) == "/clear" if pending
                  else _tui_compose_shows_idle_placeholder(screen))
    return (compose_ok and not _tui_pane_shows_guard_busy(screen)
            and not _TUI_JOB_ACTIVE.is_set() and not _TUI_TURN_BUSY.is_set())


def _reset_empty_session(screen, ids):
    return (ids == set() and bool(re.search(r"(?m)^\s*Cursor Agent\s*$", screen))
            and _tui_compose_line(screen).lower().startswith("plan, search")
            and _reset_screen_safe(screen))


def _tui_verified_reset(source):
    """One paste/Enter; confirm a new chat ID or closed store + empty start UI.

    A persisted ambiguous operation blocks automatic replay after restart.
    Human keyboard input cannot be locked; recapture immediately before each
    key and refuse to delete changed input or send keys into an active turn.
    """
    previous = _tui_json_load(_reset_journal_path()) or {}
    before_pid, before_ids = _reset_identity_wait()
    screen = _tui_capture_pane()
    if previous.get("phase") in {"prepared", "pasted", "submitted", "unknown"}:
        if (before_pid == previous.get("pid") and _reset_empty_session(screen, before_ids)
                and previous.get("phase") in {"submitted", "unknown"}):
            _reset_journal_write(previous, "confirmed", confirmation="previous_store_closed_and_empty_start_screen")
            return True
        raise RuntimeError("이전 /clear 결과 미확인 — 자동 재전송 없이 확인 필요")
    if before_pid and _reset_empty_session(screen, before_ids):
        _reset_journal_write({"pid": before_pid, "source": source}, "confirmed", confirmation="already_empty")
        return True
    if not before_pid:
        raise RuntimeError(tui_dead_message())
    if before_ids is None:
        raise RuntimeError(RESET_IDENTITY_UNKNOWN_MSG)
    if before_ids == set():
        raise RuntimeError(RESET_IDENTITY_EMPTY_STORE_MSG)
    if not _reset_screen_safe(_tui_capture_pane()):
        raise RuntimeError("커서가 작업 중이거나 입력칸에 글이 남아 있습니다. 끝난 뒤 다시 보내 주세요.")
    record = {"source": source, "pane": TMUX_PANE, "pid": before_pid,
              "before_ids": sorted(before_ids), "operation_id": str(time.time_ns())}
    _reset_journal_write(record, "prepared")
    submitted = False
    pasted = False
    try:
        buffer = "cursor-reset-" + record["operation_id"]
        proc = _tmux("load-buffer", "-b", buffer, "-", input_text="/clear")
        if proc.returncode:
            raise RuntimeError("/clear buffer 준비 실패")
        if (not _reset_screen_safe(_tui_capture_pane()) or _reset_identity() != (before_pid, before_ids)
                or (source == "context-guard" and (not JOBS.empty() or is_awaiting_human()
                    or _context_guard_inflight_active() or _context_guard_transcript_blocks_clear()))):
            raise RuntimeError("/clear 입력 전 상태 변경")
        proc = _tmux("paste-buffer", "-b", buffer, "-d", "-p", "-t", TMUX_PANE)
        pasted = True
        _reset_journal_write(record, "pasted")
        if proc.returncode:
            raise RuntimeError("/clear paste 결과 불명")
        time.sleep(TUI_SUBMIT_DELAY)
        if (not _reset_screen_safe(_tui_capture_pane(), pending=True) or _reset_identity() != (before_pid, before_ids)
                or (source == "context-guard" and (not JOBS.empty() or is_awaiting_human()
                    or _context_guard_inflight_active() or _context_guard_transcript_blocks_clear()))):
            raise RuntimeError("/clear 제출 전 입력 또는 작업 상태 변경")
        # Persist BEFORE Enter: process death must never authorize a replay.
        submitted = True
        _reset_journal_write(record, "submitted")
        proc = _tmux("send-keys", "-t", TMUX_PANE, TUI_SUBMIT_KEY)
        if proc.returncode:
            raise RuntimeError("/clear Enter 결과 불명")
        deadline = time.monotonic() + 10.0
        empty_observations = 0
        while time.monotonic() < deadline:
            pid, ids = _reset_identity()
            screen = _tui_capture_pane()
            if pid != before_pid:
                raise RuntimeError("/clear 확인 중 Cursor 프로세스 변경")
            if ids and ids - before_ids and _reset_screen_safe(screen):
                _reset_journal_write(record, "confirmed", after_ids=sorted(ids), confirmation="new_live_chat_id")
                return True
            empty_observations = empty_observations + 1 if _reset_empty_session(screen, ids) else 0
            if empty_observations >= 2:
                _reset_journal_write(record, "confirmed", confirmation="previous_store_closed_and_empty_start_screen")
                return True
            time.sleep(0.2)
        raise RuntimeError("/clear 초기화 미확인 — 완료 알림과 재전송 보류")
    except Exception:
        cancelled = not pasted
        if pasted and not submitted:
            screen = _tui_capture_pane()
            if (_reset_screen_safe(screen, pending=True)
                    and _reset_identity() == (before_pid, before_ids)):
                _tmux("send-keys", "-t", TMUX_PANE, "Escape")
                time.sleep(TUI_SUBMIT_DELAY)
                if _reset_screen_safe(_tui_capture_pane(), pending=True):
                    _tui_erase_compose(len("/clear"))
                    cancelled = _tui_compose_shows_idle_placeholder(_tui_capture_pane())
        _reset_journal_write(record, "cancelled" if cancelled else "unknown")
        raise


def _handle_tui_reset_locked(source):
    global _HARVEST_GEN
    auto = source == "context-guard"
    if auto and _context_guard_ready_to_clear() is None:
        return False
    if not tui_session_alive():
        if not auto:
            _deliver_user_reset_error(tui_dead_message())
        return False
    # No queue/harvest/awaiting-human mutation until Cursor confirms reset.
    try:
        _tui_verified_reset(source)
    except Exception as exc:
        print(f"{LOG_KEY} reset not confirmed: {exc}", file=sys.stderr)
        if not auto:
            _deliver_user_reset_error(exc)
        else:
            rec = _tui_json_load(_reset_journal_path()) or {}
            if rec.get("phase") == "unknown" and not rec.get("notified"):
                deliver_mesh_event("report", tr('자동 /clear 결과가 미확인이라 반복을 멈췄습니다. 현재 입력과 세션을 확인해야 합니다.'))
                _reset_journal_write(rec, "unknown", notified=True)
        return False
    _HARVEST_GEN += 1
    if not auto:
        dropped = drain_pending_jobs()
        set_awaiting_human()
        _tui_inflight_clear()
        if dropped:
            print(f"{LOG_KEY} /clear 대기잡 {dropped}건 폐기", file=sys.stderr)
    reset_cursor_harvest_state()
    forget_suggested_replies()
    if not auto:
        notify_tui_cleared()
    return True


def maybe_auto_clear_idle_context(now=None, screen=None):
    """Idle + 상태줄 used% ≥ CUB_CONTEXT_CLEAR_PCT 이면 /clear. /context 주입 금지.

    판정은 idle 에서만: 잡·턴 busy·대기 큐·compose 입력·approval/model picker 없음.
    성공 시에만 쿨다운을 열고 report 1줄을 보낸다. T-260906-011.
    T-260907-019: 자동 clear 는 새 capture·TUI 증거·활성 일기장 종료 증거·composer lock
    재검사를 통과한 뒤에만 수행. 불명이면 세션을 보존한다.
    """
    global _CONTEXT_GUARD_LAST_AT
    if CUB_CONTEXT_CLEAR_PCT <= 0:
        return False
    now = time.time() if now is None else float(now)
    if _CONTEXT_GUARD_LAST_AT and (now - _CONTEXT_GUARD_LAST_AT) < CUB_CONTEXT_CLEAR_COOLDOWN_SEC:
        return False
    if _TUI_JOB_ACTIVE.is_set() or _TUI_TURN_BUSY.is_set():
        return False
    if not JOBS.empty():
        return False
    if screen is None:
        try:
            screen = _tui_capture_pane()
        except (OSError, subprocess.SubprocessError):
            return False
    if not _tui_compose_shows_idle_placeholder(screen):
        return False
    if _tui_pane_shows_approval_overlay(screen) or _tui_pane_shows_model_picker(screen):
        return False
    if _tui_pane_shows_guard_busy(screen):
        return False
    raw = _context_guard_footer_percent(screen)
    if raw is None:
        return False
    try:
        used = float(raw)
    except (TypeError, ValueError):
        return False
    if used < CUB_CONTEXT_CLEAR_PCT:
        return False
    if not tui_session_alive():
        return False
    # A failed automatic attempt also gets a cooldown; never keep re-pasting it.
    _CONTEXT_GUARD_LAST_AT = now
    if not handle_tui_reset(source="context-guard"):
        return False
    deliver_mesh_event(
        "report",
        tr('컨텍스트 {v0}% — 자동 /clear를 했습니다. 이 브릿지는 작업을 자동으로 다시 시작하지 않습니다. 필요하면 작업 체크포인트에서 이어서 진행해 주세요.', v0=raw),
    )
    print(f"{LOG_KEY} context-guard {raw}% → /clear", file=sys.stderr)
    return True


NO_SUGGESTED_TAIL_INSTRUCTION = (
    "사용자 지시: 답변 끝에 추천답변 태그·복사용 후속 답변·확인 문구를 자동으로 붙이지 않는다. "
    "이전 대화의 추천답변 작성 지시보다 이 지시를 우선한다. 사용자가 답장 초안을 명시적으로 요청한 경우에만 요청한 내용을 제공한다."
)


def with_suggested_tail_instruction(text):
    """Remove old bridge suffixes without adding instructions to model input."""
    return strip_suggested_tail_instruction(text)


def strip_suggested_tail_instruction(text):
    """Keep both current and previously stored instruction tails out of mirrors."""
    raw = (text or "").rstrip()
    for marker in (LEGACY_CURRENT_SUGGESTED_TAIL_INSTRUCTION, LEGACY_SUGGESTED_TAIL_INSTRUCTION, NO_SUGGESTED_TAIL_INSTRUCTION):
        if raw.endswith(marker):
            return raw[:-len(marker)].rstrip()
    return raw


def _tui_paste(prompt, *, interrupt=False):
    with composer_lock():
        _tui_paste_unlocked(prompt, interrupt=interrupt)


def _tui_pane_shows_running_stop_cue(screen):
    """Running / ctrl+c to stop 등 실제 턴을 끊을 수 있는 표시만 True.

    승인·모델 피커·빈 compose 에서는 False — 빈칸 C-c 는 취소 패널 회귀다
    (T-260914-017).
    """
    if _tui_pane_shows_approval_overlay(screen):
        return False
    if _tui_pane_shows_choice_menu(screen):
        return False
    if _tui_pane_shows_model_picker(screen):
        return False
    if _tui_repl_shows_turn_started(screen):
        return True
    if _tui_pane_shows_steer_overlay(screen):
        return True
    tail = "\n".join((screen or "").splitlines()[-16:])
    low = tail.lower()
    if "ctrl+c" in low or "ctrl-c" in low or "⌃c" in tail or "to stop" in low:
        return True
    if re.search(r"(?i)\brunning\b", tail) and "run everything" not in low:
        return True
    if re.search(r"(?i)\bgenerating\b", tail) or re.search(r"(?i)\bthinking\b", tail):
        return True
    return False


# busy 중 사람 중지 요청만 Ctrl+C. 일반 follow-up 은 줄서기(C-c 없음).
_BUSY_STOP_REQUEST_RE = re.compile(
    r"(?is)^\s*(?:"
    r"그만(?:해|둬|쳐|하(?:자|세요|요)?|하기)?"
    r"|멈춰(?:라|줘|요|세요)?"
    r"|중단(?:해(?:줘|주세요)?|하기)?"
    r"|취소(?:해(?:줘|주세요)?|하기)?"
    r"|stop(?:\s+it)?"
    r"|cancel(?:\s+it)?"
    r"|abort"
    r")\s*[!.。]*\s*$"
)


def is_busy_stop_request(text):
    """텔레그램 본문이 busy 중지키워드(그만해/멈춰/stop/취소 등)인지."""
    return bool(_BUSY_STOP_REQUEST_RE.match((text or "").strip()))


def _tui_paste_chunks(text):
    # Cursor 2026.10.01 createStdinForInk decodes each raw read independently.
    # Keep paced paste frames below the observed 1024-byte read boundary and
    # split only between code points. Do not change the running CLI/session.
    chunk, size = [], 0
    for char in text:
        width = len(char.encode("utf-8"))
        if size + width > 512:
            yield "".join(chunk)
            chunk, size = [], 0
        chunk.append(char)
        size += width
    if chunk:
        yield "".join(chunk)


def _tui_paste_unlocked(prompt, *, interrupt=False):
    original = (prompt or "").rstrip("\n")
    payload = with_suggested_tail_instruction(original)
    payload = payload.rstrip("\n")
    if not payload:
        return
    # 본문은 send-keys 로 치지 않는다. Space 는 스크롤백/follow-up 목록에서
    # 입력칸으로 초점을 옮긴다 — 없으면 Enter 가 steer 로 먹혀 compose 에
    # 글만 남는다 (ENTER-TRACE-1537).
    # T-260914-017: interrupt=True 이고 Running/ctrl+c to stop 이면 Ctrl+C 후 paste.
    # 빈칸·승인 오버레이에서는 C-c 를 보내지 않는다.
    path = newest_transcript_path()
    screen = _tui_capture_pane()
    if getattr(_COMPOSER_LOCK_HELD, "auto_clear", False):
        if _context_guard_ready_to_clear(screen=screen) is None:
            raise RuntimeError("context-guard: state changed before paste")
    if _tui_dialog_open(screen):  # paste guard
        _tui_block(screen, payload, 0)
    if interrupt:
        if _tui_pane_shows_running_stop_cue(screen):
            print(f"{LOG_KEY} busy stop — Ctrl+C 후 paste", file=sys.stderr)
            _tmux("send-keys", "-t", TMUX_PANE, "C-c")
            time.sleep(TUI_SUBMIT_DELAY)
            screen = _tui_capture_pane()
            if _tui_dialog_open(screen):
                _tui_block(screen, payload, 0)
        else:
            print(f"{LOG_KEY} interrupt 요청이지만 stop cue 없음 — C-c 생략", file=sys.stderr)
    chunks = list(_tui_paste_chunks(payload))
    start = _tui_resume_chunk(payload, chunks, screen) if SUBMIT_SCREEN_GUARD and _TUI_HELD else 0
    if start:
        print(f"{LOG_KEY} 입력칸에 남은 글에 이어서 붙인다 ({start}/{len(chunks)})", file=sys.stderr)
    elif _tui_is_native_slash_prompt(payload):
        # Hermes live: Space+/clear 는 /fleet-clear·/session-clear 스킬 팔레트.
        print(f"{LOG_KEY} TUI 슬래시 — Space 생략", file=sys.stderr)
    elif SUBMIT_SCREEN_GUARD and _tui_submit_view(screen)[0] == "unknown":
        print(f"{LOG_KEY} 입력칸이 안 보이는 화면 — Space 생략", file=sys.stderr)
    elif not _tui_layout_skip_keys(screen):
        _tmux("send-keys", "-t", TMUX_PANE, "Space")
        time.sleep(TUI_SUBMIT_DELAY)
    else:
        print(f"{LOG_KEY} Waiting 크롬 — Space 생략", file=sys.stderr)
    before = None if start else screen
    for number, chunk in enumerate(chunks[start:], start):
        # T-261225-072: 이름 없는 버퍼는 같은 tmux 서버의 다른 붙이기와 섞인다. 조각마다 제 이름을 쓴다.
        buffer = "cursor-paste-" + uuid.uuid4().hex
        if _tmux("load-buffer", "-b", buffer, "-", input_text=chunk).returncode:
            raise RuntimeError("TUI paste buffer load failed; message not submitted")
        try:
            if getattr(_COMPOSER_LOCK_HELD, "auto_clear", False):
                if _context_guard_ready_to_clear() is None:
                    raise RuntimeError("context-guard: state changed before paste-buffer")
            if SUBMIT_SCREEN_GUARD:
                _tui_stop_if_dialog(payload, before, number)  # chunk guard
            if _tmux("paste-buffer", "-p", "-d", "-b", buffer, "-t", TMUX_PANE).returncode:
                raise RuntimeError("TUI paste failed; message not submitted")
        except BaseException:
            try:
                _tmux("delete-buffer", "-b", buffer)  # 붙이지 못한 제 버퍼를 남기지 않는다
            except Exception:  # noqa: BLE001
                pass
            raise
        time.sleep(TUI_SUBMIT_DELAY)
    if SUBMIT_SCREEN_GUARD:
        _tui_wait_text_in_composer(payload, before, len(chunks))  # first submit
    _tui_send_submit_key()
    _TUI_HELD.clear()
    _DIALOG_TOLD.clear()
    _tui_confirm_submit(original, path)


def _all_transcript_paths(root=None):
    base = Path(root or TRANSCRIPT_ROOT)
    if not base.is_dir():
        return []
    out = []
    for path in base.glob("*/agent-transcripts/*/*.jsonl"):
        try:
            out.append((path.stat().st_mtime, path))
        except OSError:
            continue
    out.sort(key=lambda item: item[0])
    return [p for _, p in out]


def load_headless_transcripts():
    rec = _tui_json_load(HEADLESS_TRANSCRIPTS_FILE)
    paths = rec.get("paths") if isinstance(rec, dict) else None
    return {str(p) for p in (paths or []) if p}


def remember_headless_transcripts(new_paths):
    """헤드리스 `cursor-agent -p` 가 만든 일기장은 TUI 일기장 후보에서 영구 제외한다.

    mtime 최신순 선택이 헤드리스 일기장을 집으면 TUI 는 영영 '침묵'으로 보이고, 그 일기장의
    옛 답이 폰으로 재발송된다 (9/5 macOS 노드).
    """
    fresh = {str(p) for p in new_paths if p}
    if not fresh:
        return
    known = load_headless_transcripts()
    known |= fresh
    _tui_json_save(HEADLESS_TRANSCRIPTS_FILE, {"paths": sorted(known)[-200:]})


def list_transcript_paths(root=None):
    skip = load_headless_transcripts()
    return [p for p in _all_transcript_paths(root) if str(p) not in skip]


_PANE_OWNED_CACHE = {"at": 0.0, "pid": None, "ids": None}
_CHAT_STORE_RE = re.compile(r"/\.cursor/chats/[^/]+/([^/]+)/store\.db")
_DEFAULT_TRANSCRIPT_ROOT = os.path.join(HOME, ".cursor", "projects")


def _transcript_session_id(path):
    return Path(path).parent.name if path else ""


def _tmux_pane_pid():
    proc = _tmux("display-message", "-p", "-t", TMUX_PANE, "#{pane_pid}")
    raw = (proc.stdout or "").strip()
    if proc.returncode != 0 or not raw.isdigit():
        return None
    return int(raw)


def _direct_child_pids(pid):
    """tmux pane PID의 직계 자식만. Cursor agent가 store.db를 연다."""
    if not pid:
        return []
    try:
        proc = subprocess.run(
            ["pgrep", "-P", str(int(pid))],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [int(x) for x in (proc.stdout or "").split() if x.strip().isdigit()]


def _lsof_chat_ids_for_pid(pid):
    """한 PID의 open store.db. 실패하면 None(불명)."""
    if not pid:
        return None
    try:
        proc = subprocess.run(
            ["lsof", "-nP", "-p", str(int(pid)), "-Fn"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode not in (0, 1):
        return None
    ids = set()
    for line in (proc.stdout or "").splitlines():
        if not line.startswith("n"):
            continue
        match = _CHAT_STORE_RE.search(line)
        if match:
            ids.add(match.group(1))
    return ids


def _pane_owned_chat_ids(*, force=False):
    """명시 소유. 불명이면 None. 빈 set은 '이 pane이 연 chat store가 없음'.

    pane PID lsof만 보면 Cursor agent 자식이 연 store를 놓쳐 로컬미러가 0이 된다.
    """
    override = os.environ.get("CUB_OWNED_CHAT_IDS")
    if override is not None:
        if not override.strip():
            return None
        if override.strip() in {"-", "."}:
            return set()
        return {part.strip() for part in override.split(",") if part.strip()}
    root = Path(os.environ.get("CUB_TRANSCRIPT_ROOT") or TRANSCRIPT_ROOT)
    try:
        if root.resolve() != Path(_DEFAULT_TRANSCRIPT_ROOT).resolve():
            return None
    except OSError:
        return None
    now = time.time()
    pid = _tmux_pane_pid()
    cache = _PANE_OWNED_CACHE
    if (
        not force and cache["pid"] == pid
        and cache["ids"] is not None
        and (now - float(cache["at"] or 0)) < TUI_MIRROR_LOCAL_INTERVAL
    ):
        return cache["ids"]
    ids = _lsof_chat_ids_for_pid(pid)
    if ids is not None and not ids:
        child_ids = set()
        for cpid in _direct_child_pids(pid):
            more = _lsof_chat_ids_for_pid(cpid)
            if more:
                child_ids |= more
        if child_ids:
            ids = child_ids
    _PANE_OWNED_CACHE.update({"at": now, "pid": pid, "ids": ids})
    return ids


def _transcript_birth_ts(path):
    try:
        st = Path(path).stat()
    except OSError:
        return 0.0
    return float(getattr(st, "st_birthtime", st.st_ctime) or 0.0)


def _process_started_at():
    try:
        return float(_HEALTH.get("started_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def _handled_entry(rec, path):
    hp = rec.get("handled_paths") if isinstance(rec, dict) else None
    if not isinstance(hp, dict):
        return None
    entry = hp.get(str(path))
    return entry if isinstance(entry, dict) else None


def _transcript_is_runtime_new_session(path, rec):
    """이 프로세스 시작 이후에 생긴 경로의 최초 처리. 재시작 전 파일·이미 처리한 경로는 제외."""
    if not path:
        return False
    # A new file can contain imported history; require ownership by the live pane.
    if _transcript_session_id(path) not in (_pane_owned_chat_ids() or set()):
        return False
    if _handled_entry(rec, path):
        return False
    prev = str(rec.get("path") or "")
    if prev == str(path):
        return False
    started = _process_started_at()
    birth = _transcript_birth_ts(path)
    return bool(started and birth > started)


def _owned_transcript_paths(ids, root=None):
    """owned chat id만 glob. 전역 jsonl을 열어 usable을 만들지 않는다."""
    base = Path(root or TRANSCRIPT_ROOT)
    if not base.is_dir() or not ids:
        return []
    skip = load_headless_transcripts()
    out = []
    for sid in ids:
        if not sid or not re.fullmatch(r"[\w.-]+", sid):
            continue
        for path in base.glob(f"*/agent-transcripts/{sid}/*.jsonl"):
            if str(path) in skip:
                continue
            try:
                out.append((path.stat().st_mtime, path))
            except OSError:
                continue
    out.sort(key=lambda item: item[0])
    return [path for _, path in out]


def newest_transcript_path(root=None):
    """대상 pane이 연 chat store로 후보를 제한한다. 낡은 bound에 묶이면 터미널 답이 유실된다.

    owned is None: 불명 — bound만 읽고 전역 최신 mtime으로 다른 세션을 고르지 않는다.
    owned == set(): 이 pane이 연 chat 없음 — 남의 bound를 반환하지 않는다.
    """
    rec = load_cursor_state()
    bound_s = str(rec.get("path") or "")
    bound = Path(bound_s) if bound_s else None
    skip = load_headless_transcripts()
    owned = _pane_owned_chat_ids()
    if owned is not None:
        if not owned:
            return None
        candidates = _owned_transcript_paths(owned, root)
        usable = [
            path
            for path in candidates
            if not transcript_is_aborted_only(read_transcript_rows(path))
        ]
        if usable:
            return usable[-1]
        return None
    if bound and bound.is_file() and str(bound) not in skip:
        if not transcript_is_aborted_only(read_transcript_rows(bound)):
            return bound
        return None
    paths = list_transcript_paths(root)
    if len(paths) == 1 and str(paths[0]) not in skip:
        if not transcript_is_aborted_only(read_transcript_rows(paths[0])):
            return paths[0]
    return None


def read_transcript_rows(path):
    if not path:
        return []
    rows = []
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except OSError:
        return []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def _content_texts(row):
    msg = row.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return [content]
    texts = []
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                t = block.get("text") or ""
                if t:
                    texts.append(t)
            elif isinstance(block, str) and block:
                texts.append(block)
    return texts


def row_has_tool_use(row):
    msg = row.get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        return any(isinstance(block, dict) and block.get("type") == "tool_use" for block in content)
    return False


def cursor_flow_enabled() -> bool:
    configured = os.environ.get(CUB_FLOW_MIRROR_ENV)
    if configured is not None and configured.strip():
        return configured.strip().lower() in {"1", "true", "yes", "on"}
    return os.path.exists(CUB_FLOW_MIRROR_FLAG)


def cursor_flow_detail_enabled() -> bool:
    return _flow_progress.detail_enabled(CUB_FLOW_MIRROR_DETAIL_ENV, CUB_FLOW_MIRROR_DETAIL_FLAG)


def _tool_block_stage_detail(block) -> str:
    inp = (block or {}).get("input") or (block or {}).get("arguments") or {}
    if isinstance(inp, str):
        try:
            inp = json.loads(inp)
        except Exception:
            return ""
    if not isinstance(inp, dict):
        return ""
    for key in ("command", "cmd", "shell", "script"):
        val = inp.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


_PROGRESS_UNSAFE_RE = re.compile(
    r"(/|\\|`|\$|&&|\|\||https?://|\b(?:token|secret|password|api[_-]?key)\b)",
    re.IGNORECASE,
)


def _tool_block_input(block):
    inp = (block or {}).get("input") or (block or {}).get("arguments") or {}
    if isinstance(inp, str):
        try:
            inp = json.loads(inp)
        except Exception:
            return {}
    return inp if isinstance(inp, dict) else {}


def safe_progress_sentence(text) -> str:
    """One model-written step sentence. Commands, paths, and secrets stay out."""
    line = " ".join(str(text or "").split())
    if not line or len(line) < 4 or len(line) > 180:
        return ""
    if _PROGRESS_UNSAFE_RE.search(line):
        return ""
    return line


def _latest_tool_block(rows):
    for row in reversed(rows or []):
        msg = row.get("message") or {}
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in reversed(content):
            if isinstance(block, dict) and block.get("type") == "tool_use":
                return block
    return None


def last_tool_flow_line(rows) -> str:
    block = _latest_tool_block(rows)
    if block is None:
        return _flow_progress.FLOW_STAGE_WORK if rows else ""
    name = str(block.get("name") or "")
    detail = _tool_block_stage_detail(block)
    if cursor_flow_detail_enabled():
        return name
    return _flow_progress.classify_flow_stage(name=name, detail=detail)


_HANGUL_RE = re.compile(r"[\uac00-\ud7a3]")
CUB_FLOW_WINDOW = 6
CUB_FLOW_CARD_LIMIT = 1500
CUB_FLOW_TITLE_LIMIT = 40
CUB_FLOW_HEARTBEAT_SEC = float(os.environ.get("CUB_FLOW_HEARTBEAT_SEC") or 45)
CUB_FLOW_HEARTBEAT_MAX_TICKS = 40
# Edits share the 12/min mesh send budget with narration messages.
CUB_FLOW_MIN_EDIT_SEC = float(os.environ.get("CUB_FLOW_MIN_EDIT_SEC") or 6)
_TUI_RUNNING_COMPOSE_RE = re.compile(
    r"(?i)^add a follow-up(?:…|\.\.\.)?(?:\s{2,}(?:ctrl\+c|ctrl-c|⌃c)\s+to\s+stop)?$")
_ACTIVE_FLOW_CARD = None
_ACTIVE_FLOW_LOCK = threading.Lock()
_KST = datetime.timezone(datetime.timedelta(hours=9))


def cursor_progress_sentence(rows) -> str:
    """One card line for the latest step (T-261013-034).

    A Korean tool description that passes the safety filter is kept. Other
    descriptions (often English) fall back to the easy Korean stage line, the
    same label the Claude card shows.
    """
    block = _latest_tool_block(rows)
    if block is not None and not cursor_flow_detail_enabled():
        sentence = safe_progress_sentence(_tool_block_input(block).get("description"))
        if sentence and _HANGUL_RE.search(sentence):
            return sentence
    return last_tool_flow_line(rows)


def _flow_cap(text, limit):
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > 0:
        cut = cut[:space]
    return cut.rstrip() + "…"


def cursor_flow_title(prompt) -> str:
    """Claude flow_context_summary parity: the request's first meaningful line."""
    for raw in str(prompt or "").splitlines():
        line = " ".join(raw.strip().split())
        low = line.lower()
        if not line or low.startswith(("local_path:", "metadata:")):
            continue
        if re.fullmatch(r"\[Telegram [^\]]+\]", line):
            continue
        if low.startswith("caption:"):
            line = line.split(":", 1)[1].strip()
        if re.match(r"^from=\S+\s*\|?\s*task=", line, re.IGNORECASE):
            continue
        line = re.sub(r"^<[^>]+>\s*", "", line)
        line = re.sub(r"^\[[^\]]+\]\s*", "", line)
        line = re.sub(r"^T-\d{6}-\d+\s*(?:[—:|-]+\s*)?", "", line).strip()
        line = re.sub(r"(?:진행해\s*줘|진행해\s*주세요|해\s*줘|해\s*주세요)[.!]?\s*$", "", line).strip()
        line = _turn_mirror.mask_secrets(line).strip()
        if line:
            return _flow_cap(line, CUB_FLOW_TITLE_LIMIT)
    return "작업 진행"


def format_cursor_flow_card(steps, *, title="", done_label="", elapsed_text="", notice="", now=None):
    """Claude format_flow_mirror shape: header, recent steps, one-line footer."""
    lines = []
    for raw in steps or []:
        line = " ".join(str(raw or "").split())[:160]
        if line and (not lines or lines[-1] != line):
            lines.append(line)
    lines = lines[-CUB_FLOW_WINDOW:]
    if not lines:
        return ""
    stamp = (now or datetime.datetime.now(_KST)).astimezone(_KST).strftime("%H:%M")
    header = f"{node_label()} · {title or '작업 진행'} · 갱신 {stamp}"
    if done_label:
        footer = f"→ {done_label} · 소요 {elapsed_text}" if elapsed_text else f"→ {done_label}"
    else:
        footer = f"→ 진행중 · 현재: {lines[-1]}"
    tail = f"{footer}\n\n{notice}" if notice else footer
    available = max(1, CUB_FLOW_CARD_LIMIT - len(header) - len(tail) - 4)
    while len(lines) > 1 and len("\n".join(lines)) > available:
        lines.pop(0)
    body = "\n".join(lines)
    if len(body) > available:
        body = body[: max(1, available - 1)].rstrip() + "…"
    return f"{header}\n\n{body}\n\n{tail}"


class CursorFlowCard:
    """One progress card per turn, edited in place (Claude/Codex parity, T-261013-034).

    The model's own narration still goes out as separate messages through the
    public progress path. A failed or unconfirmed first send blocks the card for
    the turn, and a failed edit never falls back to a new message.
    """

    def __init__(self, started, title="", *, stoppable=False, gen=None, ambient=False):
        global _ACTIVE_FLOW_CARD
        self.started = started
        # T-261107-014: a turn typed in the tmux pane owns its own card; the stop
        # callback checks the terminal turn (busy) instead of the Telegram job.
        self.ambient = bool(ambient)
        self.title = cursor_flow_title(title)
        self.message_id = None
        self.attempted = False
        self.blocked = False
        self.closed = False
        self.steps = []
        self.dirty = False
        self.last_render_at = 0.0
        self.heartbeat_ticks = 0
        self.gen = gen
        self.stop_token = uuid.uuid4().hex[:12] if stoppable and STOP_BUTTON_ENABLED else ""
        self.stop_state = ""
        self.notice = ""
        # The poller thread (stop button) and the job thread (steps) share this card.
        self.lock = threading.RLock()
        self.handoff = _HANDOFF_CARD if _HANDOFF_CARD and _HANDOFF_CARD.active else None
        if self.stop_token:
            with _ACTIVE_FLOW_LOCK:
                _ACTIVE_FLOW_CARD = self

    def update(self, stage="", *, status=None):
        if not self.handoff and _HANDOFF_CARD and _HANDOFF_CARD.active:
            self.handoff = _HANDOFF_CARD
        if self.handoff:
            self.handoff.update(stage, done_label=("응답 완료" if status == "sent" else _flow_progress.flow_done_label(status)) if status else "")
            self.message_id = self.handoff.message_id
            return
        if not cursor_flow_enabled():
            return
        with self.lock:
            if self.closed:
                return
            if status:
                self._close(status)
                return
            line = " ".join(str(stage or "").split())[:160]
            if not line or (self.steps and self.steps[-1] == line):
                return
            self.steps = (self.steps + [line])[-CUB_FLOW_WINDOW * 2:]
            self.dirty = True
            if self.message_id is None:
                self._render()
            else:
                self.tick()

    def tick(self, now=None):
        """Coalesce step edits and refresh the 갱신 time like the Claude heartbeat."""
        with self.lock:
            if self.handoff or self.closed or self.blocked or not self.message_id:
                return False
            now = time.time() if now is None else now
            since = now - self.last_render_at
            if self.dirty and since >= CUB_FLOW_MIN_EDIT_SEC:
                return self._render(now=now)
            if (not self.dirty and since >= CUB_FLOW_HEARTBEAT_SEC
                    and self.heartbeat_ticks < CUB_FLOW_HEARTBEAT_MAX_TICKS):
                self.heartbeat_ticks += 1
                return self._render(now=now)
            return False

    def _markup(self):
        """The 중지 button stays only while the turn runs and no stop was tried."""
        if not self.stop_token:
            return None
        rows = [] if self.closed or self.stop_state else [[{
            "text": tr("중지"), "callback_data": f"{STOP_CALLBACK_PREFIX}:{self.stop_token}"}]]
        return json.dumps({"inline_keyboard": rows}, ensure_ascii=False)

    def _render(self, *, done_label="", notice="", now=None):
        if self.blocked:
            return False
        now = time.time() if now is None else now
        elapsed = _flow_progress.format_flow_elapsed(now - self.started) if done_label else ""
        body = format_cursor_flow_card(self.steps, title=self.title, done_label=done_label,
                                       elapsed_text=elapsed, notice=notice or self.notice)
        if not body:
            return False
        self.last_render_at = now
        self.dirty = False
        markup = self._markup()
        if self.message_id:
            deliver_mesh_event("report", body, telegram_method="editMessageText",
                               message_id=self.message_id, reply_markup=markup)
            return True
        if self.attempted:
            return False
        # Ambiguous/failed sends must not create a bubble on every next stage.
        self.attempted = True
        result = deliver_mesh_event("report", body, reply_markup=markup)
        message_id = _first_sent_message_id(result, surface="direct")
        if not message_id:
            self.blocked = True
            return False
        self.message_id = message_id
        return True

    def _close(self, status):
        global _ACTIVE_FLOW_CARD
        self.closed = True
        self.notice = ""
        with _ACTIVE_FLOW_LOCK:
            if _ACTIVE_FLOW_CARD is self:
                _ACTIVE_FLOW_CARD = None
        notice = "" if status in ("sent", "handover") else _flow_progress.recovery_notice(status, tr=tr)
        label = tr("다음 카드로 이어짐") if status == "handover" else _flow_progress.flow_done_label(status)
        if self.message_id and not self.blocked:
            self._render(done_label=label, notice=notice)
        elif notice and not self.attempted:
            # No card was shown for this turn. Interrupts and timeouts still say so once.
            self.attempted = True
            deliver_mesh_event("report", notice)

    def request_stop(self):
        """One Ctrl+C under the composer lock, only on a visibly running, empty composer.

        The intent is recorded before the key, so a later press never repeats it.
        The native transcript (turn_ended aborted) confirms the stop, not this call.
        """
        with self.lock:
            return self._request_stop_locked()

    def _request_stop_locked(self):
        if self.closed or self.stop_state or not self.message_id:
            return "ended"
        with composer_lock():
            screen = _tui_capture_pane()
            if (not tui_session_alive() or not _tui_pane_shows_running_stop_cue(screen)
                    or _tui_pane_shows_approval_overlay(screen)
                    or _tui_pane_shows_choice_menu(screen)
                    or _tui_pane_shows_model_picker(screen)
                    or _tui_pane_shows_steer_overlay(screen)
                    or not _TUI_RUNNING_COMPOSE_RE.match(_tui_compose_line(screen))):
                return "rejected"
            self.stop_state = "requested"
            try:
                proc = _tmux("send-keys", "-t", TMUX_PANE, "C-c")
                sent = getattr(proc, "returncode", 1) == 0
            except Exception:  # noqa: BLE001
                sent = False
        if not sent:
            self.stop_state = "uncertain"
        self.notice = _flow_progress.recovery_notice("stop_requested", tr=tr)
        self._render()
        print(f"{LOG_KEY} stop button {self.stop_state}", flush=True)
        return self.stop_state


ACTIVITY_EYES_ENABLED = bool_env("CUB_ACTIVITY_EYES", True)
ACTIVITY_EYES_DELAY = float(os.environ.get("CUB_ACTIVITY_EYES_DELAY_SEC") or 60)


class ActivityNotice:
    """Claude 「응답 처리 중」 parity (T-261013-036): one still message after 60s, removed at the end."""

    def __init__(self, started):
        self.started = started
        self.message_id = None
        self.attempted = False

    def tick(self, now=None):
        if not ACTIVITY_EYES_ENABLED or self.attempted:
            return False
        now = time.time() if now is None else now
        if now - self.started < ACTIVITY_EYES_DELAY:
            return False
        self.attempted = True  # One try per job; an unclear send is not repeated.
        result = deliver_mesh_event("report", tr("응답 처리 중"))
        self.message_id = _first_sent_message_id(result, surface="direct")
        return bool(self.message_id)

    def clear(self):
        mid, self.message_id = self.message_id, None
        if not mid:
            return
        try:
            tg("deleteMessage", timeout=10, chat_id=CHAT_ID, message_id=int(mid))
        except (TypeError, ValueError, Exception) as exc:  # noqa: BLE001
            print(f"{LOG_KEY} activity notice 삭제 실패: {type(exc).__name__}", file=sys.stderr)


def turn_was_aborted(rows):
    """The newest turn marker is Cursor's own 「User aborted/interrupted」 record."""
    for row in reversed(rows or []):
        if row.get("type") == "turn_ended":
            return row.get("status") == "aborted"
        if row.get("role") in {"assistant", "user"}:
            return False
    return False


def _stop_turn_running(card):
    """A phone job owns the running turn; a terminal card only while that turn is busy.

    T-261107-014: the phone-started job keeps precedence — while it runs, a press on
    a terminal card is refused like an ended request.
    """
    if _TUI_JOB_ACTIVE.is_set():
        return not getattr(card, "ambient", False)
    return bool(getattr(card, "ambient", False)) and _TUI_TURN_BUSY.is_set()


def handle_stop_callback(data, answer, message, sender):
    token = data[len(STOP_CALLBACK_PREFIX) + 1:]
    with _ACTIVE_FLOW_LOCK:
        card = _ACTIVE_FLOW_CARD
    if (card is None or not card.stop_token or token != card.stop_token or card.closed
            or str(message.get("message_id")) != str(card.message_id)
            or str((sender or {}).get("id")) != str(CHAT_ID)
            or (card.gen is not None and card.gen != _HARVEST_GEN)
            or not _stop_turn_running(card)):
        answer(tr("이미 끝난 요청입니다."))
        return
    if card.stop_state:
        answer(tr("중지는 이미 요청했습니다. 결과를 확인한 뒤 다시 시도해 주세요."))
        return
    result = card.request_stop()
    if result == "requested":
        answer(tr("중지를 요청했습니다. 중단 확인을 기다려 주세요."))
    elif result == "rejected":
        answer(tr("지금 화면에서는 중지할 수 없습니다. 커서 화면을 확인해 주세요."))
    elif result == "uncertain":
        answer(tr("중지 키 전달을 확인하지 못했습니다. 다시 누르지 말고 화면을 확인해 주세요."))
    else:
        answer(tr("이미 끝난 요청입니다."))


def _cursor_flow_close(status: str, started: float, last_stage: str, card=None) -> None:
    if card is not None:
        card.update(status=status)


def _cursor_public_text(row):
    """Only assistant public text blocks; never inspect tool or reasoning payloads."""
    if row.get("role") != "assistant":
        return ""
    msg = row.get("message") or {}
    if any(obj.get(field) for obj in (row, msg)
           for field in ("isSidechain", "isMeta", "parent_tool_use_id", "subagent_id")):
        return ""
    private = {"analysis", "thinking", "reasoning", "redacted_thinking"}
    if any(str(obj.get(field) or "").lower() in private
           for obj in (row, msg) for field in ("channel", "type")):
        return ""
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    texts = []
    for block in content:
        if isinstance(block, str):
            texts.append(block)
        elif (isinstance(block, dict) and block.get("type") == "text"
              and str(block.get("channel") or "").lower() not in private
              and isinstance(block.get("text"), str)):
            texts.append(block["text"])
    return "\n".join(texts).strip()


def _cursor_public_progress_rows(rows):
    """Return completed intermediate text plus final row boundaries in source order.

    A text-only tail remains a final candidate until another assistant message
    proves it was intermediate. JSONL rows are complete messages, not deltas.
    """
    progress = []
    candidate = None
    turn = 0
    for index, row in enumerate(rows):
        if row.get("role") == "user" or row.get("type") == "turn_ended":
            candidate = None
            turn = index
            continue
        if row.get("role") != "assistant":
            continue
        text = _cursor_public_text(row)
        has_tool = row_has_tool_use(row)
        if has_tool or text:
            if candidate:
                progress.append(candidate)
                candidate = None
        if text:
            item = (index, turn, text)
            if has_tool:
                progress.append(item)
            else:
                candidate = item
    # Boundaries must come from the same parser that numbers final receipts.
    # Public filtering must never shift those indices (for example string lists
    # or a private text row still recognized by the legacy final parser).
    finals = [index for _question, _answer, index in _assistant_final_records(rows)]
    return progress, finals


def _seed_cursor_public_progress(path, baseline):
    rec = load_cursor_state()
    entries = dict(rec.get("public_progress") or {})
    if str(path) in entries:
        return
    entries[str(path)] = {"floor": max(0, int(baseline or 0)), "sent": []}
    rec["public_progress"] = dict(list(entries.items())[-32:])
    _write(CURSOR_FILE, json.dumps(rec, ensure_ascii=False))


def _drain_cursor_public_progress(path, rows, *, baseline=None, final_index=None):
    """Receipt-backed FIFO, shared by active jobs and local/restart harvesting.

    Callers hold _HARVEST_LOCK. A failed send leaves the same event pending and
    prevents every later progress/final from overtaking it.
    """
    if not path:
        return True
    rec = load_cursor_state()
    entries = dict(rec.get("public_progress") or {})
    if str(path) not in entries:
        if baseline is None:
            job = _tui_inflight_load()
            if str(job.get("path") or "") == str(path):
                baseline = int(job.get("baseline") or 0)
            elif rec.get("path") == str(path):
                baseline = int(rec.get("rows") or 0)
            elif _transcript_is_runtime_new_session(path, rec):
                baseline = 0
            else:
                baseline = len(rows)  # First observation never replays history.
        _seed_cursor_public_progress(path, baseline)
        rec = load_cursor_state()
        entries = dict(rec.get("public_progress") or {})
    entry = dict(entries[str(path)])
    floor = int(entry.get("floor") or 0)
    seen = list(entry.get("sent") or [])
    progress, finals = _cursor_public_progress_rows(rows)
    if final_index is None:
        final_index = int((rec if rec.get("path") == str(path) else
                           (_handled_entry(rec, path) or {})).get("finals_sent") or 0)
    end = finals[final_index] if 0 <= final_index < len(finals) else len(rows)
    for index, turn, raw in progress:
        if index < floor or index > end:
            continue
        body, _suggested = split_suggested_reply(strip_trailing_reasoning(raw))
        body = _flow_progress.public_progress_text(phone_facing_answer(body))
        if not body:
            continue
        key = hashlib.sha256(f"{turn}\0{body}".encode("utf-8")).hexdigest()
        if key in seen:
            continue
        reply_kw = {}
        if 0 <= turn < len(rows) and rows[turn].get("role") == "user":
            reply_id = telegram_reply_id(user_query_text(rows[turn]))
            if reply_id:
                reply_kw["reply_to_message_id"] = reply_id
        try:
            result = deliver_mesh_event("report", body, **reply_kw)
        except Exception as exc:  # noqa: BLE001
            print(f"{LOG_KEY} public progress failed: {type(exc).__name__}", file=sys.stderr)
            return False
        if not _mesh_delivery_sent(result):
            return False
        seen.append(key)
        seen = seen[-256:]
        entry["sent"] = seen
        entry["floor"] = index + 1
        # Re-read so prompt/final bookkeeping written by delivery is preserved.
        rec = load_cursor_state()
        entries = dict(rec.get("public_progress") or {})
        entries[str(path)] = entry
        rec["public_progress"] = entries
        _write(CURSOR_FILE, json.dumps(rec, ensure_ascii=False))
    return True


def assistant_texts(rows):
    out = []
    for row in rows:
        if row.get("role") != "assistant":
            continue
        joined = "\n".join(_content_texts(row)).strip()
        if joined:
            out.append(joined)
    return out


def user_query_text(row):
    """Cursor 가 감싼 <user_query> 본문. 없으면 평문."""
    if (row or {}).get("role") != "user":
        return ""
    raw = "\n".join(_content_texts(row)).strip()
    if not raw:
        return ""
    open_at = raw.find("<user_query>")
    close_at = raw.find("</user_query>")
    if open_at >= 0 and close_at > open_at:
        return strip_suggested_tail_instruction(
            raw[open_at + len("<user_query>"):close_at].strip()
        )
    ts_open = raw.find("<timestamp>")
    ts_close = raw.find("</timestamp>")
    if ts_open >= 0 and ts_close > ts_open:
        raw = (raw[:ts_open] + raw[ts_close + len("</timestamp>"):]).strip()
    return strip_suggested_tail_instruction(raw)


def _assistant_final_records(rows):
    """[(질문, 최종답, 행 번호), ...] — 최종답과 진행 설명의 공통 턴 경계.

    Cursor transcript 는 한 턴에 순수 텍스트 assistant 행을 여러 개 남길 수 있다.
    각 행을 final 로 세면 재기동 회수 때 ALIVE·추천 칩이 반복 발송된다.
    tool_use 가 뒤따르면 앞 텍스트는 중간보고이므로 후보에서도 제외한다.
    """
    last_q = ""
    out = []

    def flush(candidate):
        if candidate:
            out.append((last_q, candidate, candidate_index))

    candidate = ""
    candidate_index = -1
    for index, row in enumerate(rows or []):
        if row.get("role") == "user":
            flush(candidate)
            candidate = ""
            q = user_query_text(row)
            if q:
                last_q = q
            continue
        if row.get("type") == "turn_ended":
            flush(candidate)
            candidate = ""
            continue
        if row.get("role") != "assistant":
            continue
        if row_has_tool_use(row):
            candidate = ""
            continue
        joined = "\n".join(_content_texts(row)).strip()
        if joined:
            candidate = joined
            candidate_index = index
    flush(candidate)
    return out


def assistant_final_pairs(rows):
    """사용자 턴별 최종답. 행 경계는 진행 설명 순서 검사와 공유한다."""
    return [(question, answer) for question, answer, _index in _assistant_final_records(rows)]


def assistant_final_texts(rows):
    """사용자 턴별 최종 assistant 텍스트. tool_use 중간보고는 제외한다."""
    return [answer for _question, answer in assistant_final_pairs(rows)]


def harvest_new_assistant(path, baseline):
    rows = read_transcript_rows(path)
    if len(rows) <= baseline:
        return ""
    texts = assistant_final_texts(rows[baseline:])
    return texts[-1] if texts else ""


def tail_is_tool_only(rows):
    if not rows:
        return False
    last = rows[-1]
    return last.get("role") == "assistant" and not _content_texts(last)


def tail_is_busy(rows):
    """turn_ended 등 role 없는 행은 busy 가 아니다. 그걸 busy 로 보면 답이 15분 동안 안 나간다.

    T-261013-034: 도구 단계에서 중단(aborted)된 턴도 끝난 턴이다. 예전엔 turn_ended 를
    건너뛰고 앞의 도구 행을 봐서, 중단 뒤에도 「입력 중」과 15분 대기가 남았다.
    """
    for last in reversed(rows or []):
        if last.get("type") == "turn_ended":
            return False
        role = last.get("role")
        if role not in {"assistant", "user"}:
            continue
        if role != "assistant":
            return True
        return row_has_tool_use(last)
    return False


def turn_has_ended(rows):
    for row in reversed(rows or []):
        if row.get("type") == "turn_ended":
            return True
        if row.get("role") in {"assistant", "user"}:
            return False
    return False


def load_cursor_state(path=None):
    rec = {}
    try:
        rec = json.loads(_read(CURSOR_FILE) or "{}")
    except json.JSONDecodeError:
        rec = {}
    history = _tui_json_load(CURSOR_FILE + ".history")
    handled = dict(history.get("handled_paths") or {})
    handled.update(rec.get("handled_paths") or {})
    if handled:
        rec["handled_paths"] = handled
    if not rec.get("telegram_prompts") and history.get("telegram_prompts"):
        rec["telegram_prompts"] = history["telegram_prompts"]
    if not rec.get("mirrored_prompts") and history.get("mirrored_prompts"):
        rec["mirrored_prompts"] = history["mirrored_prompts"]
    if path is not None and rec.get("path") != str(path):
        return {"path": str(path), "rows": 0, "last_final": ""}
    return rec


def cursor_file_baseline(path):
    rec = load_cursor_state(path)
    try:
        return int(rec.get("rows") or 0)
    except (TypeError, ValueError):
        return 0


def save_cursor(path, rows, last_final=None, finals_sent=None, delivered_final=None, last_observe_at=None,
                delivered_index=None):
    rec = load_cursor_state()
    path_changed = rec.get("path") != str(path)
    rec["path"] = str(path)
    rec["rows"] = int(rows)
    if path_changed and delivered_final is None:
        rec["delivered_final"] = ""
        rec.pop("delivered_index", None)
    if last_final is not None:
        rec["last_final"] = last_final
    if finals_sent is not None:
        rec["finals_sent"] = int(finals_sent)
    if delivered_final is not None:
        rec["delivered_final"] = delivered_final
        # 영수증 = (글, 턴 번호). 번호 없는 영수증은 옛 상태 파일과 같은 글 비교로만 쓴다.
        if delivered_index is None:
            rec.pop("delivered_index", None)
        else:
            rec["delivered_index"] = int(delivered_index)
    rec["last_observe_at"] = float(time.time() if last_observe_at is None else last_observe_at)
    if finals_sent is not None:
        hp = rec.get("handled_paths") if isinstance(rec.get("handled_paths"), dict) else {}
        hp[str(path)] = {
            "finals_sent": int(finals_sent),
            "last_final": str(rec.get("last_final") or ""),
        }
        rec["handled_paths"] = hp
    _write(CURSOR_FILE, json.dumps(rec, ensure_ascii=False))


def normalize_origin_prompt(text):
    """user_query_text 와 같은 본문 키 — 태그·꼬리 지시를 벗겨 비교한다."""
    raw = strip_suggested_tail_instruction((text or "").strip())
    if not raw:
        return ""
    fake = {"role": "user", "message": {"content": [{"type": "text", "text": raw}]}}
    return (user_query_text(fake) or raw).strip()


def _reply_key(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]


def remember_telegram_origin_prompt(text, message_id=None):
    """source=telegram 인입만 기록. 문자열 추측으로 출처를 섞지 않는다.

    T-261013-036: 같은 글의 텔레그램 메시지 번호도 남긴다. 답·설명 문장을 그 메시지에
    답장으로 단다(클로드 동형). 같은 글이 다시 오면 최신 메시지 번호가 이긴다.
    """
    key = normalize_origin_prompt(text)
    if not key:
        return
    rec = load_cursor_state()
    seen = [str(item) for item in (rec.get("telegram_prompts") or []) if str(item).strip()]
    changed = False
    if key not in seen:
        seen.append(key)
        rec["telegram_prompts"] = seen[-TELEGRAM_ORIGIN_PROMPTS_MAX:]
        changed = True
    if type(message_id) is int and message_id > 0:
        ids = dict(rec.get("telegram_reply_ids") or {})
        ids.pop(_reply_key(key), None)
        ids[_reply_key(key)] = message_id
        rec["telegram_reply_ids"] = dict(list(ids.items())[-TELEGRAM_ORIGIN_PROMPTS_MAX:])
        changed = True
    if changed:
        _write(CURSOR_FILE, json.dumps(rec, ensure_ascii=False))


def telegram_reply_id(question):
    """이 질문이 텔레그램에서 왔으면 그 메시지 번호. 터미널 질문은 None."""
    key = normalize_origin_prompt(question)
    if not key:
        return None
    value = (load_cursor_state().get("telegram_reply_ids") or {}).get(_reply_key(key))
    return value if type(value) is int and value > 0 else None


def _reply_id_for_scope(final_scope):
    """final_scope = 일기장#최종답 번호 → 그 턴 질문의 텔레그램 메시지 번호."""
    path, _, index = str(final_scope or "").rpartition("#")
    try:
        index = int(index)
    except ValueError:
        return None
    if not path or index < 0:
        return None
    records = _assistant_final_records(read_transcript_rows(Path(path)))
    if index >= len(records):
        return None
    return telegram_reply_id(records[index][0])


def is_telegram_origin_prompt(question):
    key = normalize_origin_prompt(question)
    if not key:
        return False
    rec = load_cursor_state()
    seen = {str(item) for item in (rec.get("telegram_prompts") or []) if str(item).strip()}
    return key in seen


def _prompt_mirror_keys():
    rec = load_cursor_state()
    return [str(item) for item in (rec.get("mirrored_prompts") or []) if str(item).strip()]


def was_prompt_mirrored(text):
    key = normalize_origin_prompt(text)
    return bool(key) and key in set(_prompt_mirror_keys())


def remember_prompt_mirrored(text):
    key = normalize_origin_prompt(text)
    if not key:
        return
    rec = load_cursor_state()
    seen = [str(item) for item in (rec.get("mirrored_prompts") or []) if str(item).strip()]
    if key in seen:
        return
    seen.append(key)
    rec["mirrored_prompts"] = seen[-MIRRORED_PROMPT_MAX:]
    _write(CURSOR_FILE, json.dumps(rec, ensure_ascii=False))


_HANDOFF_CARD = None


def handoff_card():
    global _HANDOFF_CARD
    if _HANDOFF_CARD is None:
        def send(body):
            return _first_sent_message_id(deliver_mesh_event("report", body, handoff=True))
        def edit(mid, body):
            result = deliver_mesh_event("report", body, handoff=True, telegram_method="editMessageText",
                                        message_id=mid)
            return any(d.get("result") in {"sent", "skipped_unchanged"} for d in result.get("deliveries", []))
        _HANDOFF_CARD = _turn_mirror.HandoffCard(
            os.path.join(STATE_DIR, f"cursor-bridge-{NAME}.handoff.json"), send, edit)
    return _HANDOFF_CARD


def begin_handoff(text, key):
    context = _turn_mirror.handoff_context(text, NODE_KEY, "cursor")
    if not context:
        if _HANDOFF_CARD is not None:
            _HANDOFF_CARD.forget()
        return False
    handoff_card().begin(context, key)
    return True


def emit_received_directive_card(text):
    """텔레그램·배차 주입 즉시 Codex식 📥 받은 지시 카드 (T-260914-021)."""
    if _turn_mirror.handoff_context(text, NODE_KEY, "cursor"):
        # The native transcript owns receipt; queued injection is not arrival.
        return False
    card = _turn_mirror.format_received_directive(text or "")
    if not card:
        return False
    if was_prompt_mirrored(text):
        return False
    try:
        deliver_mesh_event("report", card)
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} 받은 지시 카드 실패: {exc}", file=sys.stderr)
        return False
    remember_prompt_mirrored(text)
    print(f"{LOG_KEY} 받은 지시 카드", flush=True)
    return True


def emit_prompt_mirror_once(question, native_key=None):
    """터미널/배차 질문 라벨 1회. 받은지시·기존 미러와 중복하지 않는다."""
    if question and _turn_mirror.handoff_context(question, NODE_KEY, "cursor"):
        begin_handoff(question, native_key or f"{newest_transcript_path()}:{question}")
        return True
    if question and _HANDOFF_CARD and _HANDOFF_CARD.state.get("context"):
        _HANDOFF_CARD.forget()
    if not question or was_prompt_mirrored(question):
        return False
    if is_telegram_origin_prompt(question):
        return False
    body = _mirror_prompt_body(question)
    if not body:
        return False
    try:
        deliver_mesh_event("report", body)
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} prompt mirror 실패: {exc}", file=sys.stderr)
        return False
    remember_prompt_mirrored(question)
    return True


def latest_open_user_query(rows):
    """아직 텍스트-only final 이 없는 마지막 user_query (busy 중 즉시 미러용)."""
    open_q = ""
    pending = False
    for row in rows or []:
        if row.get("role") == "user":
            q = user_query_text(row)
            if q:
                open_q = q
                pending = True
            continue
        if row.get("type") == "turn_ended":
            pending = False
            continue
        if row.get("role") != "assistant":
            continue
        if row_has_tool_use(row):
            # 도구 중이면 질문은 열린 채 — pending 유지
            continue
        if "\n".join(_content_texts(row)).strip():
            pending = False
    return open_q if pending else ""


def is_dispatch_prompt(question):
    """오케/함대 배차 본문인가. 문자열 추측이 아니라 운반체 표식."""
    raw = question or ""
    return bool(
        _DISPATCH_CARRIER_RE.search(raw)
        or _DISPATCH_HEAD_RE.search(raw)
        or _DISPATCH_ROUTE_RE.search(raw)
        or _DISPATCH_FLEET_RE.search(raw)
    )


def bind_cursor_if_needed(path, finals_upto_rows=None):
    if not path:
        return
    rec = load_cursor_state()
    if rec.get("path") == str(path) and rec.get("finals_sent") is not None:
        return
    rows = read_transcript_rows(path)
    _seed_cursor_public_progress(path, finals_upto_rows if finals_upto_rows is not None else len(rows))
    sliced = rows[: int(finals_upto_rows)] if finals_upto_rows is not None else rows
    save_cursor(path, len(rows), last_final="", finals_sent=len(assistant_final_texts(sliced)))


def harvest_orphaned_finals(path):
    """그록 harvest_orphaned_tui_finals 동형. 배달은 finals_sent 커서로만 한다.

    경로가 처음이면 현재 개수로만 초기화한다 — 과거 일기장을 폰에 쏟지 않는다.
    새 텔레그램이 앞 잡을 취소해도, 이미 끝난 텍스트-only 답은 여기서 건진다.
    """
    with _HARVEST_LOCK:
        return _harvest_orphaned_finals_locked(path)


def _harvest_orphaned_finals_locked(path):
    if not path:
        return 0
    rows = read_transcript_rows(path)
    texts = assistant_final_texts(rows)
    rec = load_cursor_state()
    path_s = str(path)
    bound_path = str(rec.get("path") or "")
    if bound_path != path_s:
        # 일기장이 바뀌었다(첫 바인딩이든, 다른 일기장에서 옮겨 왔든). 옮겨 온 일기장의
        # 과거 답을 통째로 쏟으면 안 된다 — inflight 잡이 이 일기장을 가리키면 그 baseline
        # 뒤 답만, 아니면 현재 개수로 커서만 맞춘다. (9/5 macOS 노드: 헤드리스 일기장→TUI 일기장
        # 전환에 옛 답 10건이 폰으로 재발송된 사고.)
        job = _tui_inflight_load()
        if job and str(job.get("path") or "") == path_s:
            try:
                inflight_baseline = int(job.get("baseline") or 0)
            except (TypeError, ValueError):
                inflight_baseline = 0
            prior_texts = assistant_final_texts(rows[: max(inflight_baseline, 0)])
            _seed_cursor_public_progress(path, inflight_baseline)
            save_cursor(
                path,
                len(rows),
                last_final=str(rec.get("last_final") or ""),
                finals_sent=len(prior_texts),
            )
            rec = load_cursor_state(path)
            try:
                already = int(rec.get("finals_sent") or 0)
            except (TypeError, ValueError):
                already = 0
            if already > len(texts):
                already = len(texts)
            last = str(rec.get("last_final") or "")
        elif bound_path and rec.get("finals_sent") is not None and transcript_is_aborted_only(read_transcript_rows(bound_path)):
            # /clear 가 남긴 aborted-only 핀 → 같은 세션의 새 일기장. 새 일기장은 새 답만 있다.
            _seed_cursor_public_progress(path, 0)
            already = 0
            last = ""
        elif _transcript_is_runtime_new_session(path, rec):
            # 답 개수는 과거/신규 증거가 아니다. 라벨 있는 전달은 local mirror가 한다.
            # Seed before save_cursor consumes the first-observation boundary.
            _seed_cursor_public_progress(path, 0)
            save_cursor(path, len(rows), last_final="", finals_sent=0)
            if TUI_MIRROR_LOCAL:
                return 0
            already = 0
            last = ""
        elif _handled_entry(rec, path):
            entry = _handled_entry(rec, path)
            try:
                already = int(entry.get("finals_sent") or 0)
            except (TypeError, ValueError):
                already = 0
            last = str(entry.get("last_final") or "")
        else:
            save_cursor(path, len(rows), last_final=str(rec.get("last_final") or ""), finals_sent=len(texts))
            return 0
    elif rec.get("finals_sent") is None:
        save_cursor(path, len(rows), last_final=str(rec.get("last_final") or ""), finals_sent=len(texts))
        return 0
    else:
        try:
            already = int(rec.get("finals_sent") or 0)
        except (TypeError, ValueError):
            already = 0
        if already > len(texts):
            already = len(texts)
        last = str(rec.get("last_final") or "")
    sent = 0
    rec = load_cursor_state(path)
    for final_index, text in enumerate(texts[already:], start=already):
        # 같은 글이어도 새 턴이면 보낸다 — 판정은 영수증 턴 번호로 (T-261008-007).
        if not text or _receipt_covers(rec, text, final_index):
            continue
        if not _drain_cursor_public_progress(path, rows, final_index=final_index):
            return sent
        receipt = deliver_cursor_answer(text, final_scope=_final_scope(path, final_index))
        if isinstance(receipt, dict) and receipt.get("result") == "filtered_empty":
            continue
        if not _mesh_delivery_sent(receipt):
            return sent
        save_cursor(path, len(rows), last_final=text,
                    finals_sent=final_index + 1, delivered_final=text,
                    delivered_index=final_index)
        rec = load_cursor_state(path)
        last = text
        sent += 1
    if sent:
        print(f"{LOG_KEY} orphaned final harvest {sent}건", flush=True)
    return sent


def _is_reasoning_prose_para(para):
    """코드 펜스·표·목록이 아닌, 한글 0 인 영문 산문 단락."""
    s = para.strip()
    if not s or "```" in s:
        return False
    if _HANGUL_RE.search(s):
        return False
    first = s.lstrip()
    if first.startswith(("|", "- ", "* ", "#", ">", "[")) or re.match(r"^\d+[.)]\s", first):
        return False
    if _PHONE_THINKING_LINE_RE.match(s) or _is_phone_agent_meta_line(s):
        return True
    return sum(ch.isalpha() for ch in s) >= 40


def strip_trailing_reasoning(text):
    """한글 답 뒤에 이어 붙은 영문 생각 요약 덩어리를 걷는다.

    조건 전부: (1) 꼬리 단락들이 한글 0 영문 산문, (2) 그 앞 본문에 한글이 있다,
    (3) 덩어리 첫 단락이 1인칭 리즈닝 어투("I'm …", "I should …", "The user …")로 시작.
    영어 대화(본문에 한글 없음)엔 손대지 않는다 — 공개 배포 사용자 무영향.
    """
    if not STRIP_TRAILING_REASONING:
        return text
    raw = str(text or "")
    if "\n\n" not in raw:
        return text
    paras = raw.split("\n\n")
    cut = len(paras)
    while cut > 0 and _is_reasoning_prose_para(paras[cut - 1]):
        cut -= 1
    if cut == len(paras) or cut == 0:
        return text
    head = "\n\n".join(paras[:cut])
    if not _HANGUL_RE.search(head):
        return text
    tail_block = "\n\n".join(paras[cut:])
    if not (
        _REASONING_OPENER_RE.match(paras[cut].strip())
        or _REASONING_FIRST_PERSON_RE.search(tail_block)
    ):
        return text
    dropped = len(paras) - cut
    print(f"{LOG_KEY} 꼬리 생각요약 {dropped}단락 걷음", flush=True)
    return head.rstrip()



def _markdown_table_row_to_bullet(line):
    """GFM 표 한 줄을 TG용 '- a · b' 불릿으로. 구분선(| --- |)은 빈 문자열.

    phone_facing_answer 가 예전에 startswith('|') 표를 continue로 버려 CUB 티켓
    표가 폰에서 사라졌다(T-260915-001). 셀만 남기고 파이프는 걷는다.
    """
    s = str(line or "").strip()
    if not (s.startswith("|") and s.count("|") >= 2):
        return s
    cells = [c.strip() for c in s.strip("|").split("|")]
    if cells and all(not c or set(c) <= set("-: ") for c in cells):
        return ""
    body = " · ".join(c for c in cells if c)
    return f"- {body}" if body else ""


def phone_facing_answer(text, max_lines=None):
    """텔레그램 사람용 답. 세션/TUI 원문·마커·도구 덤프를 걷고 모델 발화만 남긴다.

    재현: Cursor 브릿지만 [REDACTED]·[sol-cycle]·CONFLICTING/DIRTY·코드
    펜스를 폰에 흘렸다. 마크다운 표는 삭제하지 않고 불릿으로 바꾼다. 그록 브릿지는 모델 발화만 보낸다. 3노드 cub 공용.
    줄 수는 기본 무제한(max_lines/CUB_PHONE_MAX_LINES 0). 단락 사이 빈 줄 하나는
    유지해 긴 보고의 구조가 폰에서도 읽히게 한다.
    """
    limit = PHONE_FACING_MAX_LINES if max_lines is None else max(0, int(max_lines))
    raw = strip_memory_citation(str(text or ""))
    if not raw.strip():
        return ""
    cleaned = _PHONE_MARKER_RE.sub("", raw)
    kept = []
    in_fence = False
    for line in cleaned.splitlines():
        s = line.strip()
        if not s:
            if kept and kept[-1] != "":
                kept.append("")
            continue
        if s.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if _PHONE_DUMP_LINE_RE.search(s):
            continue
        s = _PHONE_AGENT_META_PREFIX_RE.sub("", s).strip()
        if not s:
            continue
        if _is_phone_agent_meta_line(s):
            continue
        if SUGGESTED_OPEN in s or SUGGESTED_CLOSE in s:
            continue
        if s.startswith("|") and s.count("|") >= 2:
            # T-260915-001: TG는 마크다운 표를 거의 안 보여 주므로 삭제 대신 불릿.
            s = _markdown_table_row_to_bullet(s)
            if not s:
                continue
        s = strip_phone_probe_tags(s)
        if not s:
            continue
        kept.append(s)
        if limit and len([k for k in kept if k]) >= limit:
            break
    # T-261020-002: DM 장식 이모지는 클로드 브릿지와 같게 뗀다(코드 스팬 보존, 이모지뿐인 답은 원문).
    out = strip_display_emoji("\n".join(kept).strip())
    out = re.sub(r"[ \t]+$", "", out, flags=re.MULTILINE)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def _probe_cluster_repl(match):
    # 강한 토큰이 하나라도 있는 덩어리만 걷는다. SHA·pid 만 있는 덩어리는 사람 말이다.
    return " " if _PHONE_PROBE_STRONG_RE.search(match.group(0)) else match.group(0)


def strip_phone_probe_tags(line):
    """산문 한 줄에서 운영 프로브 태그 덩어리(T-260901-045)만 걷는다.

    태그가 없던 줄은 바이트 그대로 돌려준다(공백·마크다운 보존). 태그를 걷은 줄만
    남은 공백·「. .」·머리 구두점을 정리한다. 코드 펜스 안은 호출자가 이미 건넌다.
    """
    s = str(line or "")
    cleaned = _PHONE_PROBE_CLUSTER_RE.sub(_probe_cluster_repl, s)
    if cleaned == s:
        return s
    cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
    cleaned = re.sub(r"(?:\s*\.){2,}", ".", cleaned)
    cleaned = re.sub(r"^[.:;\-]+\s*", "", cleaned)
    return cleaned.strip()


def _is_phone_agent_meta_line(s):
    return bool(_PHONE_AGENT_META_LINE_RE.search(s or ""))


def _mirror_prompt_body(question):
    # T-260910-012: 사람 터미널은 기존 라벨, 배차는 보낸 지시. 터미널 라벨로 배차를
    # 에코하지 않는다(T-260910-006). 시크릿은 가린다. 도구 원로그는 여기 안 탄다.
    if is_dispatch_prompt(question):
        return _turn_mirror.format_sent_directive(question or "")
    return _turn_mirror.format_terminal_query(question or "")




# T-261107-014: 터미널(앰비언트)에서 시작한 턴의 진행 카드. 폰 턴 카드와 같은 CursorFlowCard
# 라 중지 버튼도 같다. 텔레그램 잡이 돌면 그쪽 카드가 우선이고(이 카드는 「다음 카드로
# 이어짐」으로 닫힌다), 배차(handoff) 카드가 살아 있으면 종전대로 그 카드만 갱신한다.
_AMBIENT_FLOW_CARD = None
_AMBIENT_FLOW_KEY = ""


def _ambient_flow_key(path, rows):
    idx = max((i for i, row in enumerate(rows or []) if row.get("role") == "user"), default=-1)
    return f"{path}:{idx}", idx


def _ambient_card_close(status):
    global _AMBIENT_FLOW_CARD, _AMBIENT_FLOW_KEY
    card, _AMBIENT_FLOW_CARD, _AMBIENT_FLOW_KEY = _AMBIENT_FLOW_CARD, None, ""
    if card is not None and not card.closed:
        try:
            card.update(status=status)
        except Exception as exc:  # noqa: BLE001
            print(f"{LOG_KEY} terminal card close failed: {exc}", file=sys.stderr)


def _ambient_card_open(path, rows, question):
    """Open (or keep) the card for the terminal-started turn that is running now."""
    global _AMBIENT_FLOW_CARD, _AMBIENT_FLOW_KEY
    key, _idx = _ambient_flow_key(path, rows)
    if _AMBIENT_FLOW_CARD is not None and _AMBIENT_FLOW_KEY != key:
        _ambient_card_close("handover")
    if _AMBIENT_FLOW_CARD is None:
        if not question or not cursor_flow_enabled() or is_telegram_origin_prompt(question):
            return None
        _AMBIENT_FLOW_CARD = CursorFlowCard(time.time(), question, stoppable=True, ambient=True)
        _AMBIENT_FLOW_KEY = key
    return _AMBIENT_FLOW_CARD


def _ambient_card_progress(path, rows, question, open_index):
    card = _ambient_card_open(path, rows, question)
    if card is None:
        return
    turn_rows = rows[open_index:] if open_index is not None and open_index >= 0 else rows
    stage = cursor_progress_sentence(turn_rows)
    if stage:
        card.update(stage)
    card.tick()


def _ambient_card_settle(rows):
    """The terminal turn is no longer busy: close its card the way the phone card closes."""
    if _AMBIENT_FLOW_CARD is None:
        return
    _key, idx = _ambient_flow_key(_AMBIENT_FLOW_KEY.rsplit(":", 1)[0], rows)
    turn_rows = rows[idx:] if idx >= 0 else rows
    _ambient_card_close("interrupt" if turn_was_aborted(turn_rows) else "sent")


def mirror_local_tui_turns():
    """tmux 창에 직접 친 턴을 폰으로 올린다. 그록 GRB_TUI_MIRROR_LOCAL 동형.

    켠 순간 과거 일기장은 안 쏟는다. 텔레그램 잡이 도는 동안엔 답 회수는 비킨다.
    T-260914-021: busy 중이어도 열린 터미널/배차 질문은 즉시 1회 미러한다.
    생각 중(tool_use)이면 답은 끝날 때까지 기다린다.
    """
    if not TUI_MIRROR_LOCAL:
        return 0
    path = newest_transcript_path()
    if not path:
        _TUI_TURN_BUSY.clear()
        _ambient_card_close("cancelled")
        return 0
    with _HARVEST_LOCK:
        rows = read_transcript_rows(path)
        prompt_sent = 0
        open_q = latest_open_user_query(rows)
        open_index = max((i for i, row in enumerate(rows) if row.get("role") == "user"), default=-1)
        if open_q and emit_prompt_mirror_once(open_q, f"{path}:{open_index}"):
            prompt_sent = 1
        if _TUI_JOB_ACTIVE.is_set():
            # The phone-started job owns the running turn and its card.
            _ambient_card_close("handover")
            return prompt_sent
        job = _tui_inflight_load()
        if job and job.get("text"):
            path, _, rebound = _maybe_rebind_active_transcript(
                path, int(job.get("baseline") or 0),
                job.get("prior_path") or job.get("path"), job["text"],
            )
            if rebound:
                print(f"{LOG_KEY} pending reply rebound to {path}", flush=True)
                rows = read_transcript_rows(path)
        progress_ready = _drain_cursor_public_progress(path, rows)
        if tail_is_busy(rows):
            if _HANDOFF_CARD and _HANDOFF_CARD.active:
                _HANDOFF_CARD.update(last_tool_flow_line(rows))
            else:
                _ambient_card_progress(path, rows, open_q, open_index)
            _TUI_TURN_BUSY.set()
            return prompt_sent
        if not progress_ready:
            return prompt_sent
        _TUI_TURN_BUSY.clear()
        _ambient_card_settle(rows)
        pairs = assistant_final_pairs(rows)
        rec = load_cursor_state()
        runtime_new = _transcript_is_runtime_new_session(path, rec)
        handled = _handled_entry(rec, path)
        if rec.get("path") == str(path) and rec.get("finals_sent") is not None:
            try:
                already = int(rec.get("finals_sent") or 0)
            except (TypeError, ValueError):
                already = 0
            last = str(rec.get("last_final") or "")
        elif runtime_new:
            already = 0
            last = ""
        elif handled:
            try:
                already = int(handled.get("finals_sent") or 0)
            except (TypeError, ValueError):
                already = 0
            last = str(handled.get("last_final") or "")
        else:
            save_cursor(path, len(rows), last_final=str(rec.get("last_final") or ""), finals_sent=len(pairs))
            return prompt_sent
        if already > len(pairs):
            already = len(pairs)
        # sent = 답 배달 건수(기존 계약). 질문 카드는 prompt_sent 로만 센다.
        sent = 0
        for pair_index, (question, answer) in enumerate(pairs[already:], start=already):
            if not answer:
                continue
            if not _drain_cursor_public_progress(path, rows, final_index=pair_index):
                return sent or prompt_sent
            scope = _final_scope(path, pair_index)
            if is_telegram_origin_prompt(question):
                # 텔레그램 질문의 답은 라벨 없이 간다. 브릿지 잡이 이미 보냈으면
                # (delivered 영수증) 중복 생략, 잡이 실패했거나 follow-up 큐로
                # 밀려 TUI 가 나중에 답했으면 여기서 배달한다 (2026-09-04 08:2x 유실).
                # 영수증은 글+턴 번호 — 같은 글의 새 턴은 배달한다 (T-261008-007).
                if _receipt_covers(rec, answer, pair_index):
                    last = answer
                    continue
                if not _mesh_delivery_sent(deliver_cursor_answer(answer, final_scope=scope)):
                    return sent or prompt_sent
                rec["delivered_final"] = answer
                rec["delivered_index"] = pair_index
                save_cursor(path, len(rows), delivered_final=answer, delivered_index=pair_index,
                            last_final=answer, finals_sent=pair_index + 1)
                last = answer
                sent += 1
                continue
            if _receipt_covers(rec, answer, pair_index):
                last = answer
                continue
            native_index = [i for i, row in enumerate(rows) if row.get("role") == "user"]
            key = f"{path}:{native_index[pair_index]}" if pair_index < len(native_index) else f"{path}:final:{pair_index}"
            emit_prompt_mirror_once(question, key)
            if not _mesh_delivery_sent(deliver_cursor_answer(answer, final_scope=scope)):
                return sent or prompt_sent
            rec["delivered_final"] = answer
            rec["delivered_index"] = pair_index
            save_cursor(path, len(rows), delivered_final=answer, delivered_index=pair_index,
                        last_final=answer, finals_sent=pair_index + 1)
            last = answer
            sent += 1
        save_cursor(path, len(rows), last_final=last, finals_sent=len(pairs))
        if sent or prompt_sent:
            print(f"{LOG_KEY} local mirror answers={sent} prompts={prompt_sent}", flush=True)
        return sent or prompt_sent


def tui_local_mirror_ticker():
    while True:
        time.sleep(TUI_MIRROR_LOCAL_INTERVAL)
        try:
            # 틱마다 pane 캡처 1회 — idle 가드와 공유. /context 주입 금지 (T-260906-011).
            screen = _tui_capture_pane()
            sent = mirror_local_tui_turns()
            if sent:
                print(f"{LOG_KEY} local mirror tick {sent}건", file=sys.stderr)
            maybe_auto_clear_idle_context(screen=screen)
        except Exception as exc:  # noqa: BLE001
            print(f"{LOG_KEY} local mirror 실패: {exc}", file=sys.stderr)


def _maybe_rebind_active_transcript(path, baseline, prior_path, pasted_text):
    """paste resolve 창(기본 3s) 이후 늦게 생긴 live jsonl 로 wait loop 가 회귀."""
    token = (pasted_text or "").strip()
    if not token:
        return path, baseline, False
    active = _pick_active_transcript_path(prior_path, pasted_text)
    if not active or str(active) == str(path):
        return path, baseline, False
    if not _transcript_has_pasted_user(active, token):
        return path, baseline, False
    active_rows = read_transcript_rows(active)
    rows_at_bind = len(active_rows)
    if _transcript_mtime_fresh_for_job(active):
        new_baseline = next((
            index for index in range(len(active_rows) - 1, -1, -1)
            if active_rows[index].get("role") == "user"
            and token in (user_query_text(active_rows[index]) or "\n".join(_content_texts(active_rows[index])).strip())
        ), None)
        if new_baseline is None:  # transcript changed between the matching reads
            return path, baseline, False
        bind_cursor_if_needed(active, new_baseline)
    else:
        bind_cursor_if_needed(active, rows_at_bind)
        new_baseline = rows_at_bind
    job = _tui_inflight_load()
    if job:
        started = job.get("started_at")
        job["path"] = str(active)
        job["baseline"] = new_baseline
        _tui_inflight_write(
            _inflight_payload(
                active,
                new_baseline,
                job.get("source"),
                job.get("text") or token,
                prior_path=prior_path or job.get("prior_path"),
                started_at=started,
            )
        )
    return active, new_baseline, True


def turn_still_running(rows, last_change, now=None, hard_deadline=None):
    """기본 대기(TUI_WAIT_SEC)를 넘겼어도 커서가 아직 도구를 돌리는 중이면 True.

    일기장 꼬리가 busy(도구 호출·사용자 행)이고, 최근 TUI_BUSY_STALL_SEC 안에 한 줄이라도
    자랐으면 살아 있는 턴이다. 하드캡(TUI_WAIT_MAX_SEC)을 넘기면 무조건 False.
    붙여넣기가 제출조차 안 된 경우는 꼬리가 busy 가 아니므로 예전처럼 TUI_WAIT_SEC 에 끝난다.
    """
    now = time.time() if now is None else now
    if hard_deadline is not None and now >= hard_deadline:
        return False
    if not tail_is_busy(rows):
        return False
    return (now - last_change) < TUI_BUSY_STALL_SEC


def wait_for_final(path, baseline, deadline, gen=None, *, pasted_text=None, prior_path=None):
    started = time.time()
    flow_card = CursorFlowCard(started, pasted_text or "", stoppable=True, gen=gen)
    activity = ActivityNotice(started)
    try:
        return _wait_for_final_loop(path, baseline, deadline, gen, pasted_text, prior_path,
                                    started, flow_card, activity)
    finally:
        activity.clear()


def _wait_for_final_loop(path, baseline, deadline, gen, pasted_text, prior_path, started, flow_card, activity):
    last_len = baseline
    last_change = time.time()
    last_answer = ""
    last_stage = ""
    hard_deadline = deadline - TUI_WAIT_SEC + max(TUI_WAIT_MAX_SEC, TUI_WAIT_SEC)
    extended = False
    while True:
        if _TUI_RESET.is_set():
            _cursor_flow_close("interrupt", started, last_stage, flow_card)
            return "", path
        if gen is not None and gen != _HARVEST_GEN:
            # A queued follow-up hands the running turn to the next card; it did not stop.
            handover = _GEN_REASON.get(_HARVEST_GEN) == "followup"
            _cursor_flow_close("handover" if handover else "cancelled", started, last_stage, flow_card)
            return "", path
        path, baseline, rebound = _maybe_rebind_active_transcript(
            path, baseline, prior_path, pasted_text
        )
        if rebound:
            last_len = baseline
            last_change = time.time()
            last_answer = ""
            last_stage = ""
        rows = read_transcript_rows(path)
        turn_rows = rows[int(baseline or 0):]
        with _HARVEST_LOCK:
            progress_ready = _drain_cursor_public_progress(path, rows, baseline=baseline)
        if len(rows) != last_len:
            last_len = len(rows)
            last_change = time.time()
            last_answer = harvest_new_assistant(path, baseline)
            if cursor_flow_enabled() and progress_ready:
                stage = cursor_progress_sentence(turn_rows)
                if stage and stage != last_stage:
                    last_stage = stage
                    flow_card.update(stage)
        if cursor_flow_enabled():
            flow_card.tick()
        if not flow_card.handoff:
            activity.tick()
        if progress_ready and last_answer and not tail_is_busy(rows):
            if turn_has_ended(rows) or (time.time() - last_change) >= TUI_IDLE_SEC:
                _cursor_flow_close("sent", started, last_stage, flow_card)
                return last_answer, path
        if progress_ready and turn_was_aborted(turn_rows):
            # Stop button or a local Ctrl+C. Cursor recorded the abort itself.
            _cursor_flow_close("interrupt", started, last_stage, flow_card)
            return "", path
        now = time.time()
        if now >= deadline:
            if not turn_still_running(rows, last_change, now, hard_deadline):
                _cursor_flow_close("timeout", started, last_stage, flow_card)
                return last_answer if progress_ready else "", path
            if not extended:
                extended = True
                print(
                    f"{LOG_KEY} 턴 아직 진행 중 — 대기 연장 (하드캡 {TUI_WAIT_MAX_SEC}s)",
                    flush=True,
                )
        time.sleep(TUI_POLL_INTERVAL)


TG_CHUNK = int_env("CUB_TG_CHUNK", 4096, minimum=1)
SEND_SURFACE = "direct"


def _tg_chunks(text, limit):
    remaining = text
    while len(remaining) > limit:
        cut = remaining.rfind(chr(10), 0, limit)
        if cut <= 0:
            cut = limit
        yield remaining[:cut]
        remaining = remaining[cut:].lstrip(chr(10))
    if remaining:
        yield remaining


def deliver_mesh_event(
    kind, body, *, task_id=None, reply_markup=None, telegram_code_entity=None,
    telegram_method=None, message_id=None, final_scope=None, reply_to_message_id=None, handoff=False
):
    """Send one message straight to the Telegram Bot API.

    The maintainer internal build routes delivery through a private message
    bus; this public build has no such bus, so delivery is a direct
    `sendMessage` call. kind/task_id are accepted and ignored here.
    reply_markup is forwarded on the first chunk only, so a confirm button
    can sit on the suggestion bubble.
    """
    payload = str(body or "").strip()
    if not payload:
        return {"deliveries": []}
    if kind == "final":
        global _LAST_FINAL_BODY, _LAST_FINAL_SCOPE
        with _LAST_FINAL_LOCK:
            if body and body == _LAST_FINAL_BODY and final_scope == _LAST_FINAL_SCOPE:
                print(f"{LOG_KEY} final skip duplicate len={len(body)}", flush=True)
                return {"result": "skipped_duplicate", "deliveries": []}
    if DRY_RUN:
        print(f"{LOG_KEY} dry-run send {kind} len={len(payload)}", flush=True)
        return {"result": "dry_run", "deliveries": []}
    if telegram_method == "editMessageText" and message_id:
        res = tg("editMessageText", chat_id=CHAT_ID, message_id=message_id, text=payload[:TG_CHUNK])
        ok = bool(res and (res.get("ok") or "message is not modified" in str(res.get("description", ""))))
        return {"deliveries": [{"surface": SEND_SURFACE, "result": "sent" if ok else "failed", "message_id": message_id}]}
    deliveries = []
    first = True
    for chunk in _tg_chunks(payload, TG_CHUNK):
        extra = {}
        if first and reply_to_message_id:
            extra["reply_to_message_id"] = reply_to_message_id
        if first and reply_markup:
            extra["reply_markup"] = reply_markup
            first = False
        else:
            first = False
        res = tg("sendMessage", chat_id=CHAT_ID, text=chunk, **extra)
        if not res or not res.get("ok"):
            print(f"telegram sendMessage failed: {res}", file=sys.stderr)
            deliveries.append({"surface": SEND_SURFACE, "result": "failed"})
            continue
        deliveries.append(
            {
                "surface": SEND_SURFACE,
                "result": "sent",
                "message_id": (res.get("result") or {}).get("message_id"),
            }
        )
    print(
        f"{LOG_KEY} send {kind} sent={sum(1 for d in deliveries if d.get('result') == 'sent')} "
        f"deliveries={len(deliveries)}",
        flush=True,
    )
    if kind == "final" and deliveries and all(
        item.get("result") == "sent" for item in deliveries
    ):
        with _LAST_FINAL_LOCK:
            _LAST_FINAL_BODY = body or ""
            _LAST_FINAL_SCOPE = final_scope
    return {"deliveries": deliveries}


def _first_sent_message_id(mesh_result, surface=None):
    if surface is None:
        surface = SUGGESTED_SURFACE
    for delivery in (mesh_result or {}).get("deliveries", []):
        if not isinstance(delivery, dict):
            continue
        if delivery.get("surface") == surface and delivery.get("result") == "sent":
            mid = delivery.get("message_id")
            if mid:
                return mid
    return None


def _read_approval_store():
    try:
        with open(APPROVAL_STORE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_approval_store(store):
    tmp = APPROVAL_STORE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(store, fh, ensure_ascii=False)
    os.replace(tmp, APPROVAL_STORE_FILE)


def clear_approval_store():
    try:
        os.unlink(APPROVAL_STORE_FILE)
    except FileNotFoundError:
        pass


# T-261013-036: the native approval modal lists its own keys (Run (once) (y) /
# Add …to allowlist? (tab) / Run Everything (shift+tab) / Skip … (esc or n)).
# Claude parity: one button per option shown on the screen, not Run Everything only.
APPROVAL_OPTIONS = (
    ("once", "한 번 실행", re.compile(r"(?i)run \(once\)"), "y"),
    ("skip", "건너뛰기", re.compile(r"(?i)\bskip\b.*(?:\(esc\b|\bn\))", re.S), "n"),
    ("allow", "허용 목록에 추가", re.compile(r"(?i)to allowlist\?\s*\(tab\)"), "Tab"),
    ("all", "모두 실행(이후 자동)", re.compile(r"(?i)run everything\s*\(shift\+tab\)"), "BTab"),
)


def approval_modal_details(screen):
    """The active modal's counter, command lines, reason and the options it offers."""
    active = _tui_active_approval_text(screen)
    lines = [line.strip() for line in active.splitlines()]
    counter, command, reason, seen_question = "", [], "", False
    for line in lines:
        match = re.match(r"(?i)^approval\s+(\d+)\s+of\s+(\d+)$", line)
        if match:
            counter = f"{match[1]}/{match[2]}"
            continue
        if re.match(r"(?i)^run this command\?$", line):
            seen_question = True
            continue
        if not line or re.fullmatch(r"[─━│┃┌┐└┘├┤┬┴┼═\s]+", line):
            continue
        if not seen_question:
            if counter:
                command.append(re.sub(r"^\$\s+", "$ ", line))
        elif not reason and not any(opt[2].search(line) for opt in APPROVAL_OPTIONS) \
                and not re.search(r"(?i)\((?:y|tab|shift\+tab|esc or)\b", line) \
                and not line.startswith(("→", "->", "←")):
            reason = line
    options = [opt for opt in APPROVAL_OPTIONS if opt[2].search(active)]
    return {
        "counter": counter,
        "command": _turn_mirror.mask_secrets(" ".join(command))[:400],
        "reason": _turn_mirror.mask_secrets(reason)[:200],
        "options": options,
    }


def approval_card_text(details):
    head = tr("커서가 명령 실행 승인을 기다립니다")
    if details.get("counter"):
        head += f" ({details['counter']})"
    parts = [head + "."]
    if details.get("command"):
        parts.append(details["command"])
    if details.get("reason"):
        parts.append(details["reason"])
    tail = tr("버튼을 누르면 커서 화면에서 그 항목을 고릅니다.")
    if any(opt[0] == "all" for opt in details.get("options") or []):
        tail += " " + tr("「모두 실행」은 이 세션의 다음 명령도 묻지 않고 실행합니다.")
    return "\n".join(parts) + "\n\n" + tail


def approval_options_markup(cid, options):
    buttons = [{"text": tr(label), "callback_data": f"{APPROVAL_CALLBACK_PREFIX}:{cid}:{key}"}
               for key, label, _pattern, _tmux_key in options]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    return json.dumps({"inline_keyboard": rows}, ensure_ascii=False)


def approval_run_everything_markup(cid):
    return json.dumps(
        {
            "inline_keyboard": [
                [
                    {
                        "text": APPROVAL_BUTTON_TEXT,
                        "callback_data": f"{APPROVAL_CALLBACK_PREFIX}:{cid}",
                    }
                ]
            ]
        },
        ensure_ascii=False,
    )


def approval_done_markup():
    return json.dumps(
        {
            "inline_keyboard": [
                [
                    {
                        "text": APPROVAL_DONE_BUTTON_TEXT,
                        "callback_data": APPROVAL_DONE_CALLBACK,
                    }
                ]
            ]
        },
        ensure_ascii=False,
    )


def mark_approval_pressed(chat_id, message_id, label=None):
    if not chat_id or not message_id:
        return
    markup = approval_done_markup() if label is None else json.dumps(
        {"inline_keyboard": [[{"text": "✅ " + label, "callback_data": APPROVAL_DONE_CALLBACK}]]},
        ensure_ascii=False)
    try:
        res = tg(
            "editMessageReplyMarkup",
            timeout=10,
            chat_id=chat_id,
            message_id=int(message_id),
            reply_markup=markup,
        )
        if not res or not res.get("ok"):
            print(f"{LOG_KEY} approval button mark 실패: {res}", file=sys.stderr)
    except (TypeError, ValueError, Exception) as exc:  # noqa: BLE001
        print(f"{LOG_KEY} approval button mark 실패: {exc}", file=sys.stderr)


def surface_tui_approval():
    """활성 Approval 모달 하나당 Telegram 버튼을 정확히 한 번 노출한다."""
    if not APPROVAL_SURFACE_ENABLED or not tui_session_alive():
        return 0
    screen = _tui_capture_pane()
    signature = _tui_approval_signature(screen)
    if not signature:
        clear_approval_store()
        return 0
    current = _read_approval_store()
    if current.get("signature") == signature and current.get("cid"):
        return 0
    cid = uuid.uuid4().hex[:12]
    details = approval_modal_details(screen)
    options = details["options"] or [opt for opt in APPROVAL_OPTIONS if opt[0] == "all"]
    result = deliver_mesh_event(
        "report",
        approval_card_text(details),
        reply_markup=approval_options_markup(cid, options),
    )
    if not _mesh_delivery_sent(result):
        return 0
    _write_approval_store(
        {
            "cid": cid,
            "signature": signature,
            "message_id": _first_sent_message_id(result),
            "options": [opt[0] for opt in options],
            "ts": time.time(),
        }
    )
    register_question_pin(f"approval:{cid}", _first_sent_message_id(result))
    print(f"{LOG_KEY} approval 버튼 노출", flush=True)
    return 1


def approval_surface_ticker():
    while True:
        try:
            if _SEND_NOW_CARD and tui_session_alive():
                reconcile_send_now_card(_tui_capture_pane())
        except Exception as exc:  # noqa: BLE001
            print(f"{LOG_KEY} 지금 반영 안내 정리 실패: {type(exc).__name__}", file=sys.stderr)
        try:
            surface_tui_approval()
        except Exception as exc:  # noqa: BLE001
            print(f"{LOG_KEY} approval 감시 실패: {exc}", file=sys.stderr)
        try:
            surface_tui_choice_menu()
        except Exception as exc:  # noqa: BLE001
            print(f"{LOG_KEY} choice 감시 실패: {exc}", file=sys.stderr)
        try:
            surface_tui_model_picker()
        except Exception as exc:  # noqa: BLE001
            print(f"{LOG_KEY} model 피커 감시 실패: {exc}", file=sys.stderr)
        try:
            sync_question_pins()
        except Exception as exc:  # noqa: BLE001
            print(f"{LOG_KEY} 질문 카드 고정 정리 실패: {type(exc).__name__}", file=sys.stderr)
        time.sleep(APPROVAL_POLL_INTERVAL)


def _read_choice_store():
    try:
        with open(CHOICE_STORE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_choice_store(store):
    tmp = CHOICE_STORE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(store, fh, ensure_ascii=False)
    os.replace(tmp, CHOICE_STORE_FILE)


def clear_choice_store():
    try:
        os.unlink(CHOICE_STORE_FILE)
    except FileNotFoundError:
        pass


# ── 미응답 질문 카드 고정 (T-261107-009) ─────────────────────────────────────────
# 코덱스 브릿지 T-261107-007 과 같은 계약. 고정은 표시일 뿐 답변·권한·완료 근거가 아니다.
# - 대상 = 봇이 보낸 열린 질문 카드(승인·선택·ACP 권한)의 원본 메시지, 소유자 개인 대화에서만.
# - 열려 있는 동안 조용히 고정(pinChatMessage), 답·닫힘·만료 때 그 카드만 해제(unpinChatMessage).
#   unpinAllChatMessages 는 쓰지 않는다. 사용자가 직접 고정한 메시지는 건드리지 않는다.
# - 틱당 네트워크 호출 최대 1회. 고정/해제별 60초 간격 최대 3회. 호출 전에 소유 필드를 저장해
#   응답이 유실돼도 그 카드만 해제할 수 있다. 네트워크 I/O 는 잠금 밖에서 한다.
_QUESTION_PIN_LOCK = threading.Lock()


def _read_question_pin_store():
    try:
        with open(QUESTION_PIN_STORE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_question_pin_store(store):
    tmp = QUESTION_PIN_STORE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(store, fh, ensure_ascii=False)
    os.replace(tmp, QUESTION_PIN_STORE_FILE)


def _question_pin_message_id(value):
    if isinstance(value, bool):
        return None
    try:
        mid = int(value)
    except (TypeError, ValueError):
        return None
    return mid if mid > 0 else None


def register_question_pin(key, message_id, *, chat_id=None, created=None, **extra):
    """카드를 보낸 직후 호출한다. message_id 가 없거나 불확실하면 고정 대상이 아니다."""
    mid = _question_pin_message_id(message_id)
    if not key or mid is None:
        return False
    item = {
        "message_id": mid,
        "message_chat_id": str(CHAT_ID if chat_id is None else chat_id),
        "created": float(time.time() if created is None else created),
        "status": "open",
    }
    item.update(extra)
    with _QUESTION_PIN_LOCK:
        store = _read_question_pin_store()
        store[str(key)] = item
        _write_question_pin_store(store)
    return True


def resolve_question_pin(key, status="answered"):
    """답변·닫힘을 기록한다. 고정 해제는 다음 틱의 sync_question_pins 가 한다."""
    with _QUESTION_PIN_LOCK:
        store = _read_question_pin_store()
        item = store.get(str(key))
        if not item or item.get("status") == status:
            return False
        item["status"] = status
        _write_question_pin_store(store)
    return True


def _question_card_pending(key, item, now):
    created = item.get("created")
    if isinstance(created, bool) or not isinstance(created, (int, float)):
        return False
    if not (0 <= now - created < QUESTION_PIN_TTL):
        return False
    if item.get("status") not in {"open", "uncertain"}:
        return False
    kind, _, cid = str(key).partition(":")
    if kind == "approval":
        current = _read_approval_store()
    elif kind == "choice":
        current = _read_choice_store()
    else:
        return True
    return bool(cid) and str(current.get("cid") or "") == cid and not current.get("handled")


def sync_question_pins(now=None):
    """이 기능이 관리하는 고정만 맞춘다. 틱당 텔레그램 호출은 최대 1회."""
    chat_id = str(CHAT_ID)
    if not chat_id.isdecimal() or int(chat_id) <= 0:
        return None
    now = time.time() if now is None else now
    if flood_gate_remaining() > 0:
        return None  # T-261206-147: 쿨다운 중엔 부르지 않는다 — 재시도 상한도 깎지 않는다.
    chosen = None
    with _QUESTION_PIN_LOCK:
        store = _read_question_pin_store()
        drop = []
        for key, item in store.items():
            if not isinstance(item, dict):
                drop.append(key)
                continue
            mid = item.get("message_id")
            if isinstance(mid, bool) or type(mid) is not int or mid <= 0 \
                    or item.get("message_chat_id") != chat_id:
                continue
            pending = _question_card_pending(key, item, now)
            if pending and item.get("pin_confirmed") is True:
                continue
            if not pending and not item.get("pin_managed"):
                drop.append(key)  # 고정한 적 없는 닫힌 카드는 치울 것이 없다.
                continue
            action = "pinChatMessage" if pending else "unpinChatMessage"
            same_action = item.get("pin_action") == action
            if same_action and (item.get("pin_attempts", 0) >= QUESTION_PIN_MAX_ATTEMPTS
                                or now < item.get("pin_retry_at", 0)):
                continue
            attempt = item.get("pin_attempts", 0) + 1 if same_action else 1
            item.update(pin_managed=True, pin_confirmed=None, pin_action=action,
                        pin_attempts=attempt, pin_retry_at=now + QUESTION_PIN_RETRY_SEC)
            chosen = (key, mid, action, attempt, pending)
            break
        for key in drop:
            store.pop(key, None)
        if chosen or drop:
            _write_question_pin_store(store)
    if chosen is None:
        return None
    key, mid, action, attempt, pending = chosen
    params = {"chat_id": chat_id, "message_id": mid}
    if pending:
        params["disable_notification"] = "true"
    try:
        result = tg(action, timeout=5, **params)
    except Exception:  # noqa: BLE001
        result = None
    if not (isinstance(result, dict) and result.get("ok") is True and result.get("result") is True):
        return action  # 소유권과 재시도 상한은 유지하고 답변 경로는 건드리지 않는다.
    with _QUESTION_PIN_LOCK:
        store = _read_question_pin_store()
        item = store.get(key)
        if (not isinstance(item, dict) or item.get("message_id") != mid
                or item.get("pin_action") != action or item.get("pin_attempts") != attempt):
            return action
        if pending:
            item["pin_confirmed"] = True
        else:
            store.pop(key, None)  # 해제 확인 = 소유 종료
        _write_question_pin_store(store)
    return action


class _QuestionPinHooks:
    """ACP 통로(cursor_acp_bridge)가 브릿지 모듈을 import 하지 않고 카드를 등록·해결하는 창구."""

    register = staticmethod(register_question_pin)
    resolve = staticmethod(resolve_question_pin)


def choice_menu_markup(cid, options):
    rows = []
    for item in options or []:
        key = str(item.get("key") or "").strip().lower()
        label = str(item.get("label") or key).strip()
        if not key:
            continue
        rows.append(
            [
                {
                    "text": f"[{key}] {label}"[:64],
                    "callback_data": f"{CHOICE_CALLBACK_PREFIX}:{cid}:{key}"[:64],
                }
            ]
        )
    return json.dumps({"inline_keyboard": rows}, ensure_ascii=False)


def choice_done_markup(options, chosen=""):
    rows = []
    for item in options or []:
        key = str(item.get("key") or "").strip().lower()
        label = str(item.get("label") or key).strip()
        if not key:
            continue
        mark = "✅ " if key == chosen else ""
        rows.append(
            [
                {
                    "text": f"{mark}[{key}] {label}"[:64],
                    "callback_data": CHOICE_DONE_CALLBACK,
                }
            ]
        )
    return json.dumps({"inline_keyboard": rows}, ensure_ascii=False)


def mark_choice_pressed(chat_id, message_id, options, chosen):
    if not chat_id or not message_id:
        return
    try:
        res = tg(
            "editMessageReplyMarkup",
            timeout=10,
            chat_id=chat_id,
            message_id=int(message_id),
            reply_markup=choice_done_markup(options, chosen),
        )
        if not res or not res.get("ok"):
            print(f"{LOG_KEY} choice button mark 실패: {res}", file=sys.stderr)
    except (TypeError, ValueError, Exception) as exc:  # noqa: BLE001
        print(f"{LOG_KEY} choice button mark 실패: {exc}", file=sys.stderr)


def surface_tui_choice_menu():
    """Letter-key overlay 하나당 Telegram 버튼을 정확히 한 번 노출한다."""
    if not CHOICE_SURFACE_ENABLED or not tui_session_alive():
        return 0
    screen = _tui_capture_pane()
    menu = _tui_choice_menu(screen)
    signature = _tui_choice_signature(screen)
    if not menu or not signature:
        clear_choice_store()
        return 0
    current = _read_choice_store()
    if current.get("signature") == signature and current.get("cid"):
        return 0
    cid = uuid.uuid4().hex[:12]
    labels = ", ".join(f"[{item['key']}] {item['label']}" for item in menu["options"])
    result = deliver_mesh_event(
        "report",
        tr('Cursor 선택 화면이 떴습니다. 버튼을 누르면 그 키를 넣습니다.\n{v0}', v0=labels),
        reply_markup=choice_menu_markup(cid, menu["options"]),
    )
    if not _mesh_delivery_sent(result):
        return 0
    _write_choice_store(
        {
            "cid": cid,
            "signature": signature,
            "options": menu["options"],
            "message_id": _first_sent_message_id(result),
            "ts": time.time(),
        }
    )
    register_question_pin(f"choice:{cid}", _first_sent_message_id(result))
    print(f"{LOG_KEY} choice 버튼 노출 {labels}", flush=True)
    return 1


def handle_choice_callback(data, answer, message=None):
    if data == CHOICE_DONE_CALLBACK:
        answer()
        return
    prefix = f"{CHOICE_CALLBACK_PREFIX}:"
    if not data.startswith(prefix):
        answer(tr('알 수 없는 버튼입니다.'))
        return
    rest = data[len(prefix) :]
    cid, sep, key = rest.partition(":")
    key = key.strip().lower()
    current = _read_choice_store()
    if not current or cid != str(current.get("cid") or "") or not key:
        answer(tr('만료된 선택 버튼입니다.'))
        return
    if current.get("handled"):
        answer(tr('이미 처리한 선택 버튼입니다.'))
        return
    if not tui_session_alive():
        clear_choice_store()
        answer(tr('커서 창이 꺼져 있습니다.'))
        return
    screen = _tui_capture_pane()
    signature = _tui_choice_signature(screen)
    if not signature or signature != str(current.get("signature") or ""):
        clear_choice_store()
        answer(tr('선택 화면이 이미 닫혔거나 바뀌었습니다.'))
        return
    allowed = {str(item.get("key") or "").lower() for item in (current.get("options") or [])}
    if key not in allowed:
        answer(tr('이 화면에 없는 선택입니다.'))
        return
    proc = _tmux("send-keys", "-t", TMUX_PANE, "-l", key)
    if getattr(proc, "returncode", 0) not in (0, None):
        answer(tr('선택 키를 넣지 못했습니다.'))
        return
    answer(tr("[{key}]를 골랐습니다.", key=key))
    mid = message.get("message_id") if isinstance(message, dict) else None
    mark_choice_pressed(
        CHAT_ID,
        mid or current.get("message_id"),
        current.get("options") or [],
        key,
    )
    current["handled"] = True
    current["handled_key"] = key
    current["handled_at"] = time.time()
    _write_choice_store(current)
    resolve_question_pin(f"choice:{cid}", "answered")
    print(f"{LOG_KEY} choice [{key}] 선택", flush=True)


# ── /model — Cursor TUI 모델 피커를 폰에서 고른다 ─────────────────────────────
# 실측 2026-09-04 20:1x (Athena cursor 세션):
#   compose 에 "/model" 을 붓고 Enter → 피커("Available models … Type to filter • Enter to select")
#   피커 안에서는 키를 한 글자씩 넣어야 필터가 먹는다(send-keys -l 한 덩이는 통째로 버려짐).
#   "Filter: fable 5.1" → 매치 1건에 → 가 서고 Enter 로 확정, 피커가 닫히며 상태줄 모델명이 바뀐다.
_MODEL_PICKER_HEAD_RE = re.compile(r"(?im)^\s*(?:available models|models matching\b.*)\s")
_MODEL_PICKER_FOOT_RE = re.compile(r"(?i)(?:type|edit prompt) to filter\s*•\s*enter to select")
_MODEL_STATUS_RE = re.compile(r"^\s*(?P<model>[A-Za-z][\w .+-]*?)\s*·")
# 새 세션은 컨텍스트 칸이 아직 없어 상태줄에 「·」가 없다(2026-11-16 실측, T-261116-012):
#   `  Claude Opus 5 300K High                    Run Everything`
_MODEL_STATUS_PLAIN_RE = re.compile(r"^\s*(?P<model>[A-Za-z][\w .+-]*?)\s{2,}run everything\b", re.IGNORECASE)


# compose 줄: 빈 placeholder 또는 우리가 부은 "/model …" (팔레트가 그 아래 열린다).
_IDLE_COMPOSE_RE = re.compile(
    r"^\s*(?:→|->)\s*(?:add a follow-up|plan,\s*search|/model\b)", re.IGNORECASE
)


def _tui_picker_region(screen):
    """피커는 compose(→ Add a follow-up) 아래에 그려진다. 그 위 스크롤백에 남은
    'Available models' 같은 옛 출력(이 세션이 실험하며 찍은 것 포함)은 보지 않는다."""
    lines = (screen or "").splitlines()
    start = -1
    for idx, line in enumerate(lines):
        if _IDLE_COMPOSE_RE.match(line):
            start = idx
    if start < 0:
        return ""
    return "\n".join(lines[start + 1 :])


def _tui_pane_shows_model_picker(screen):
    text = _tui_picker_region(screen)
    return bool(_MODEL_PICKER_HEAD_RE.search(text) and _MODEL_PICKER_FOOT_RE.search(text))


def _tui_model_picker_rows(screen):
    """피커에 보이는 (선택됨, 모델명) 목록. 열 사이 공백 2칸 이상을 구분자로 본다."""
    rows = []
    lines = _tui_picker_region(screen).splitlines()
    inside = False
    for line in lines:
        if _MODEL_PICKER_HEAD_RE.match(line + "\n"):
            inside = True
            continue
        if not inside:
            continue
        if _MODEL_PICKER_FOOT_RE.search(line) or re.match(r"^\s*\d+-\d+ of \d+", line):
            break
        s = line.strip()
        if not s or s.lower().startswith("filter:") or s.startswith("modify)"):
            continue
        selected = s.startswith("→") or s.startswith("->")
        s = s.lstrip("→->").strip()
        name = re.split(r"\s{2,}", s, maxsplit=1)[0].strip()
        if name and not name.lower().startswith("max mode"):
            rows.append((selected, name))
    return rows


def _tui_current_model(screen=None):
    """상태줄 첫 칸 `Claude Fable 5.1 · 86% · 19 files` 의 모델명. 못 읽으면 ""."""
    text = screen if screen is not None else _tui_capture_pane()
    for line in (text or "").splitlines():
        if "run everything" in line.lower():
            m = _MODEL_STATUS_RE.match(line) or _MODEL_STATUS_PLAIN_RE.match(line)
            if m:
                # 좁은 창에서는 `GPT-5.5 272K· 37%` 처럼 컨텍스트 칸이 붙어 온다.
                return re.sub(r"\s+\d+K$", "", m.group("model").strip())
    return ""


def _tui_wait_screen(pred, timeout):
    deadline = time.time() + max(0.2, float(timeout))
    screen = ""
    while time.time() < deadline:
        screen = _tui_capture_pane()
        if pred(screen):
            return True, screen
        time.sleep(0.25)
    return False, screen


def _tui_close_model_picker():
    _tmux("send-keys", "-t", TMUX_PANE, "Escape")
    time.sleep(0.3)


def _tui_erase_compose(chars):
    for _ in range(max(0, int(chars))):
        _tmux("send-keys", "-t", TMUX_PANE, "BSpace")
    time.sleep(MODEL_KEY_DELAY)


# ── 모델 이름 접기·맞추기 (T-261116-006) ──────────────────────────────────────
# `cursor-agent models` 는 `<id> - <Label>` 한 줄에 변형 하나다(예: `Claude Opus 5.5 1M High Fast`).
# TUI 피커·상태줄은 기본 이름에 문맥·노력을 붙여 보인다(`Claude Opus 5.5 300K Extra High`).
# 둘 다 같은 규칙으로 기본 이름까지 접어 비교한다.
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_ZERO_WIDTH_RE = re.compile("[\u200b-\u200f\u2060-\u2064\ufeff]")
_MODEL_VARIANT_TAIL_RE = re.compile(
    r"\s+(?:\d+(?:\.\d+)?[KkMm]|None|Minimal|Low|Medium|High|Extra\s+High|Extra|XHigh|Max|"
    r"No\s+Thinking|Thinking|Fast)$",
    re.IGNORECASE,
)


def _fold_model_label(label):
    """변형 꼬리(1M·300K·노력·Thinking·Fast)·괄호(NO ZDR)·폭 없는 글자를 걷어 기본 이름만 남긴다."""
    s = _ZERO_WIDTH_RE.sub("", _ANSI_ESCAPE_RE.sub("", str(label or "")))
    s = re.sub(r"\([^)]*\)", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    while True:
        folded = _MODEL_VARIANT_TAIL_RE.sub("", s).strip()
        if folded == s:
            return s
        s = folded


def _model_key(name):
    return _fold_model_label(name).lower()


def _model_boundary_match(want_key, row_key):
    """want 가 row 안에 단어 경계로 들어 있는가. 버전이 이어지면 아니다("opus 5" ≠ "opus 5.5")."""
    if not want_key or not row_key:
        return False
    pattern = r"(?<![0-9a-z])" + re.escape(want_key) + r"(?![0-9]|\.[0-9])"
    return re.search(pattern, row_key) is not None


def _known_model_keys():
    return {_model_key(n) for n in list(MODEL_MENU) + model_menu_names(refresh=False) if n}


def _pick_model_row(want, rows, known_keys=frozenset()):
    """피커 줄 [(선택됨, 이름)] 에서 want 에 맞는 줄 번호. 없으면 None.

    1) 접은 이름이 같은 줄이 먼저다(맨 위가 아니어도).
    2) 없으면 단어 경계로 들어 있는 줄. 지금 선택된 줄이 맞으면 그 줄(옛 동작), 아니면 첫 줄.
       메뉴에 있는 모델 이름을 골랐으면 메뉴의 다른 모델 줄은 맞는 줄로 치지 않는다
       ("GPT-5.4" 가 "GPT-5.4 Mini" 를 고르면 안 된다).
    """
    want_key = _model_key(want)
    if not want_key or not rows:
        return None
    keys = [_model_key(name) for _sel, name in rows]
    for idx, key in enumerate(keys):
        if key == want_key:
            return idx
    exact_known = want_key in known_keys
    candidates = [
        idx for idx, key in enumerate(keys)
        if _model_boundary_match(want_key, key) and not (exact_known and key in known_keys and key != want_key)
    ]
    if not candidates:
        return None
    selected = next((i for i, (sel, _n) in enumerate(rows) if sel), None)
    return selected if selected in candidates else candidates[0]


def _tui_selected_model_row(screen):
    rows = _tui_model_picker_rows(screen)
    return next((name for sel, name in rows if sel), None)


def _tui_move_model_selection(rows, start, target):
    """팔레트 → 줄을 Down 으로 target 까지 옮긴다. 한 칸마다 화면을 다시 읽어 그 줄이 선택됐는지 확인한다.

    Up 은 쓰지 않는다 — 입력칸의 이전 글 넘기기와 겹칠 수 있다. 확인이 한 번이라도 어긋나면
    (False, 화면) 이고 호출자가 입력칸을 비운다. Enter 는 여기서 치지 않는다.
    """
    if start is None or target is None or target <= start or target - start > MODEL_NAV_MAX_STEPS:
        return False, ""
    screen = ""
    for step in range(start + 1, target + 1):
        expected = _model_key(rows[step][1])
        _tmux("send-keys", "-t", TMUX_PANE, "Down")

        def moved(s, expected=expected):
            if not _tui_pane_shows_model_picker(s):
                return False
            name = _tui_selected_model_row(s)
            return name is not None and _model_key(name) == expected

        ok, screen = _tui_wait_screen(moved, MODEL_PICKER_WAIT)
        if not ok:
            return False, screen
    return True, screen


def tui_select_model(target):
    """compose 에 "/model <target>" 를 붓고 팔레트에서 target 줄을 골라 Enter. (ok, 메시지).

    피커 안에서 글자를 치는 길은 버렸다: 매치 목록이 줄어들 때마다 재렌더가 키를 삼켜
    0.4초 간격으로도 "fable 5.1" 이 "ble 5.1" 로 들어갔다(2026-09-04 20:3x 실측). 팔레트
    인자형("/model [filter]")은 compose 붓기라 한 덩이로 들어가고 Enter 가 바로 확정한다.
    T-261116-006: "Claude Opus 5" 필터에는 "Claude Opus 5.5" 도 걸린다. 맞는 줄이 첫 줄이 아니면
    Down 으로 옮기고 확인한 뒤에만 Enter 를 친다. 맞는 줄이 없으면 다른 모델을 고르지 않는다.
    """
    want = (target or "").strip()
    if not want:
        return False, "모델 이름이 비어 있습니다."
    if not tui_session_alive():
        return False, "커서 창이 꺼져 있습니다."
    screen = _tui_capture_pane()
    if _tui_pane_shows_approval_overlay(screen):
        return False, "승인 화면이 떠 있습니다. 먼저 처리해 주세요."
    if _tui_pane_shows_choice_menu(screen):
        return False, "선택 화면이 떠 있습니다. 먼저 처리해 주세요."
    if _tui_pane_shows_model_picker(screen):
        # 터미널에서 연 피커가 떠 있으면 닫고 팔레트 인자형으로 간다(피커 타이핑은 키를 삼킨다).
        _tui_close_model_picker()
        screen = _tui_capture_pane()
    if SUBMIT_SCREEN_GUARD and _tui_submit_view(screen)[0] == "dialog":  # model guard
        return False, "선택 화면이 떠 있습니다. 먼저 처리해 주세요."
    if not _tui_compose_is_placeholder(screen):
        return False, "입력칸에 글이 남아 있습니다. 지금은 모델을 바꿀 수 없습니다."
    # 우리가 여는 팔레트는 감시 티커가 다시 폰에 띄우지 않게 먼저 표시한다.
    store = _read_model_store()
    store.update({"picker_open": True, "ts": time.time()})
    _write_model_store(store)
    typed = f"/model {want}"
    _tmux("send-keys", "-t", TMUX_PANE, "-l", typed)

    def palette_ready(s):
        return _tui_pane_shows_model_picker(s) and bool(_tui_model_picker_rows(s))

    ok, screen = _tui_wait_screen(palette_ready, MODEL_PICKER_WAIT)
    rows = _tui_model_picker_rows(screen) if ok else []
    selected = next((i for i, (sel, _n) in enumerate(rows) if sel), None)
    pick = _pick_model_row(want, rows, _known_model_keys())
    if pick is None or selected is None:
        _tui_erase_compose(len(typed) + 2)
        if not ok or not rows:
            return False, f"'{want}'에 맞는 모델이 없습니다. 입력칸을 비웠습니다."
        shown = rows[selected][1] if selected is not None else rows[0][1]
        return False, f"'{want}' 로는 {shown} 이(가) 골라져서 넣지 않았습니다. 이름을 더 정확히 보내 주세요."
    chosen = rows[pick][1]
    navigated = pick != selected
    if navigated:
        moved, screen = _tui_move_model_selection(rows, selected, pick)
        if not moved:
            _tui_erase_compose(len(typed) + 2)
            return False, f"'{want}' 줄({chosen})로 옮기지 못해 넣지 않았습니다. 입력칸을 비웠습니다."
    _tmux("send-keys", "-t", TMUX_PANE, "Enter")
    ok, screen = _tui_wait_screen(lambda s: not _tui_pane_shows_model_picker(s), MODEL_PICKER_WAIT)
    if not ok:
        return False, "선택은 넣었지만 창이 닫히지 않았습니다. 커서 화면을 확인해 주세요."
    time.sleep(0.5)
    if navigated:
        # 옮겨 고른 줄은 상태줄이 그 모델로 바뀌는 것까지 본다. 다르면 성공이라고 하지 않는다.
        _tui_wait_screen(lambda s: _model_key(_tui_current_model(s)) == _model_key(chosen), MODEL_PICKER_WAIT)
    now = _tui_current_model()
    if now and (_model_key(now) == _model_key(chosen) or (not navigated and want.lower() in now.lower())):
        return True, f"모델 → {now}"
    if now and navigated:
        return False, f"{chosen} 줄을 골랐지만 상태줄은 {now} 입니다. 커서 화면을 확인해 주세요."
    return True, f"모델 {chosen}을(를) 선택했습니다" + (f" (상태줄: {now})" if now else "")


def _read_model_store():
    try:
        with open(MODEL_STORE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_model_store(store):
    tmp = f"{MODEL_STORE_FILE}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(store, fh, ensure_ascii=False)
    os.replace(tmp, MODEL_STORE_FILE)


# ── /model 버튼 목록 = `cursor-agent models` 실측 (T-261116-006) ────────────────
# 2026-11-16 실측(CLI 2026.11.13): "Available models", 빈 줄, `<id> - <Label>` 280줄, 빈 줄, "Tip: …".
# 변형(문맥·노력·Fast·Thinking)을 접어 기본 이름 하나로 묶고, 주력 가족마다 최신판이 먼저 오게
# 줄 세운다. Auto 는 뺀다(옛 고정 목록에도 없었다. 손으로 `/model auto` 는 그대로 된다).
_CURSOR_MODELS_LINE_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._\-]*)\s+-\s+(\S.*?)\s*$")
_MODEL_MAIN_FAMILIES = (
    re.compile(r"^claude opus\b", re.IGNORECASE),
    re.compile(r"^claude fable\b", re.IGNORECASE),
    re.compile(r"^claude sonnet\b", re.IGNORECASE),
    re.compile(r"^gpt\b", re.IGNORECASE),
    re.compile(r"^composer\b", re.IGNORECASE),
    re.compile(r"^(?:cursor )?grok\b", re.IGNORECASE),
    re.compile(r"^gemini\b", re.IGNORECASE),
)
_MODEL_LIST_LOCK = threading.Lock()
_MODEL_LIST_STATE = {"running": False, "attempt_at": 0.0}


def _model_version(name):
    m = re.search(r"\d+(?:\.\d+)*", name or "")
    return tuple(int(p) for p in m.group(0).split(".")) if m else ()


def _sort_model_names(names):
    """주력 가족(Claude Opus·Fable·Sonnet·GPT·Composer·Grok·Gemini)을 돌아가며 최신판부터,
    그다음 나머지(첫 단어순·최신판부터). 같은 판은 CLI 목록 순서를 지킨다."""
    families = {}
    others = []
    for name in names:
        fam = next((i for i, rx in enumerate(_MODEL_MAIN_FAMILIES) if rx.search(name)), None)
        (others if fam is None else families.setdefault(fam, [])).append(name)
    ranked = []
    for fam, members in families.items():
        for rank, name in enumerate(sorted(members, key=_model_version, reverse=True)):
            ranked.append((rank, fam, name))
    ranked.sort(key=lambda item: (item[0], item[1]))
    others = sorted(sorted(others, key=_model_version, reverse=True), key=lambda n: n.split(" ", 1)[0].lower())
    return [name for _rank, _fam, name in ranked] + others


def parse_cursor_models(text):
    """`cursor-agent models` 출력 → 접은 모델 이름 목록. 읽을 줄이 없으면 []."""
    names = []
    seen = set()
    for raw in (text or "").splitlines():
        line = _ZERO_WIDTH_RE.sub("", _ANSI_ESCAPE_RE.sub("", raw))
        m = _CURSOR_MODELS_LINE_RE.match(line)
        if not m:
            continue
        model_id = m.group(1).lower()
        name = _fold_model_label(m.group(2))
        if model_id in ("auto", "default") or not name or name.lower() == "auto":
            continue
        # `cursor-grok-4.6-*` 도 CLI 이름 그대로 쓴다: 2026-11-16 01:5x 실측 TUI 피커는 "Grok 4.6"
        # 이다(9월 상태줄의 "Cursor Grok" 이 아니다). 앞에 "Cursor " 를 붙이면 그 버튼은 못 고른다.
        # 텔레그램 callback_data 는 64바이트까지다. 넘치는 이름은 버튼으로 못 고른다.
        if len(f"{MODEL_CALLBACK_PREFIX}:{name}".encode("utf-8")) > 64:
            continue
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        names.append(name)
    return _sort_model_names(names)


def _cursor_cli_path():
    found = shutil.which(CURSOR_BIN)
    if found:
        return found
    fallback = os.path.join(HOME, ".local", "bin", "cursor-agent")
    return fallback if os.path.isfile(fallback) and os.access(fallback, os.X_OK) else ""


def _run_cursor_models():
    path = _cursor_cli_path()
    if not path:
        raise FileNotFoundError(f"{CURSOR_BIN} not found")
    proc = subprocess.run(
        [path, "models"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=MODEL_LIST_TIMEOUT_S,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"rc={proc.returncode}")
    return proc.stdout or ""


def _read_model_list_cache():
    """(이름 목록, 받은 시각). 없거나 깨졌으면 ([], 0.0)."""
    try:
        with open(MODEL_LIST_CACHE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return [], 0.0
    if not isinstance(data, dict) or not isinstance(data.get("names"), list):
        return [], 0.0
    names = [n.strip() for n in data["names"] if isinstance(n, str) and n.strip()]
    try:
        ts = float(data.get("ts") or 0)
    except (TypeError, ValueError):
        ts = 0.0
    return names, ts


def _write_model_list_cache(names):
    tmp = f"{MODEL_LIST_CACHE_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"ts": time.time(), "names": list(names)}, fh, ensure_ascii=False)
    os.replace(tmp, MODEL_LIST_CACHE_FILE)


def refresh_model_list_cache():
    """`cursor-agent models` 를 읽어 캐시를 새로 쓴다. 실패·0개면 캐시를 건드리지 않고 []."""
    try:
        names = parse_cursor_models(_run_cursor_models())
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} model 목록 갱신 실패: {type(exc).__name__}: {_redact_log_text(exc)}", file=sys.stderr)
        return []
    if not names:
        print(f"{LOG_KEY} model 목록 갱신 실패: 읽은 모델 0개", file=sys.stderr)
        return []
    _write_model_list_cache(names)
    print(f"{LOG_KEY} model 목록 갱신 {len(names)}개", flush=True)
    return names


def _model_list_refresh_worker():
    try:
        refresh_model_list_cache()
    finally:
        with _MODEL_LIST_LOCK:
            _MODEL_LIST_STATE["running"] = False


def _start_model_list_refresh():
    """뒤 스레드로 한 번만 새로 받는다. 텔레그램 루프는 기다리지 않는다. 시작했으면 True."""
    if MODEL_MENU_OVERRIDE or DRY_RUN:
        return False
    with _MODEL_LIST_LOCK:
        now = time.time()
        if _MODEL_LIST_STATE["running"] or now - _MODEL_LIST_STATE["attempt_at"] < MODEL_LIST_RETRY_S:
            return False
        _MODEL_LIST_STATE.update(running=True, attempt_at=now)
    try:
        threading.Thread(target=_model_list_refresh_worker, name="cub-model-list", daemon=True).start()
    except Exception:  # noqa: BLE001
        with _MODEL_LIST_LOCK:
            _MODEL_LIST_STATE["running"] = False
        raise
    return True


def model_menu_names(refresh=True):
    """메뉴에 그릴 모델 이름. CUB_MODEL_MENU(명시) > 실측 목록 캐시 > 고정 목록.
    캐시가 없거나 CUB_MODEL_MENU_TTL_S 가 지났으면 뒤에서 새로 받고, 이번에는 있는 목록을 그린다."""
    if MODEL_MENU_OVERRIDE:
        return list(MODEL_MENU)
    names, ts = _read_model_list_cache()
    age = time.time() - ts
    if refresh and (not names or age < 0 or age > MODEL_MENU_TTL_S):
        _start_model_list_refresh()
    return names or list(MODEL_MENU)


def _stored_menu_names(store):
    names = store.get("menu_names") if isinstance(store, dict) else None
    if not isinstance(names, list):
        return []
    return [n for n in names if isinstance(n, str) and n.strip()]


def model_menu_markup(current="", page=0, names=None):
    """모델 버튼을 2열·페이지로 나눈다. 한 줄 스택은 텔레그램이 아래를 자른다."""
    names = list(names) if names else model_menu_names()
    current_key = _model_key(current) if current else ""
    size = max(1, int(MODEL_PAGE_SIZE))
    cols = max(1, int(MODEL_MENU_COLUMNS))
    pages = max(1, (len(names) + size - 1) // size) if names else 1
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 0
    page = page % pages
    chunk = names[page * size : page * size + size]
    rows = []
    row = []
    for name in chunk:
        # 상태줄은 `Claude Opus 5.5 300K Extra` 처럼 문맥·노력이 붙는다. 접은 이름으로 비교한다.
        mark = "✅ " if current_key and _model_key(name) == current_key else ""
        row.append({"text": f"{mark}{name}", "callback_data": f"{MODEL_CALLBACK_PREFIX}:{name}"[:64]})
        if len(row) >= cols:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if pages > 1:
        rows.append(
            [
                {"text": "◀", "callback_data": f"{MODEL_PAGE_CALLBACK}:{(page - 1) % pages}"},
                {"text": f"{page + 1}/{pages}", "callback_data": f"{MODEL_PAGE_CALLBACK}:{page}"},
                {"text": "▶", "callback_data": f"{MODEL_PAGE_CALLBACK}:{(page + 1) % pages}"},
            ]
        )
    rows.append([{"text": tr('✖ 닫기'), "callback_data": MODEL_CLOSE_CALLBACK}])
    return json.dumps({"inline_keyboard": rows}, ensure_ascii=False)


def is_model_command(text):
    return slash_token(text) == "/model"


def handle_model_command(text):
    """/model → 메뉴, /model <이름> → 바로 적용. clb /model 동형."""
    arg = (text or "").strip()[len("/model") :].strip()
    if arg:
        ok, msg = tui_select_model(arg)
        deliver_mesh_event("report" if ok else "error", msg)
        return
    current = _tui_current_model() if tui_session_alive() else ""
    label = current or "모름"
    names = model_menu_names()
    result = deliver_mesh_event(
        "report",
        tr('현재 커서 모델: {v0}\n바꿀 모델을 골라 주세요. 누르면 커서 창에 바로 적용합니다.', v0=label),
        reply_markup=model_menu_markup(current, names=names),
    )
    # 그린 목록을 남겨 둔다 — 그 사이 목록이 새로 받아져도 이 메뉴의 버튼·페이지가 그대로 먹는다.
    _write_model_store({"menu_message_id": _first_sent_message_id(result), "ts": time.time(), "menu_names": names})


def surface_tui_model_picker():
    """터미널에서 직접 연 모델 피커를 폰에 한 번 노출한다 (Approval 버튼 동형)."""
    if not MODEL_SURFACE_ENABLED or not tui_session_alive():
        return 0
    screen = _tui_capture_pane()
    store = _read_model_store()
    if not _tui_pane_shows_model_picker(screen):
        if store.get("picker_open"):
            store["picker_open"] = False
            _write_model_store(store)
        return 0
    if store.get("picker_open"):
        return 0
    current = _tui_current_model(screen)
    names = model_menu_names()
    result = deliver_mesh_event(
        "report",
        tr('커서 모델 선택창이 열렸습니다. 여기서 고르셔도 됩니다.'),
        reply_markup=model_menu_markup(current, names=names),
    )
    if not _mesh_delivery_sent(result):
        return 0
    store.update(
        {"picker_open": True, "menu_message_id": _first_sent_message_id(result), "ts": time.time(), "menu_names": names}
    )
    _write_model_store(store)
    print(f"{LOG_KEY} model 피커 노출", flush=True)
    return 1


def handle_model_callback(data, answer, message=None):
    if data == MODEL_CLOSE_CALLBACK:
        if tui_session_alive() and _tui_pane_shows_model_picker(_tui_capture_pane()):
            _tui_close_model_picker()
            answer(tr('선택창을 닫았습니다.'))
        else:
            answer()
        return
    if data.startswith(f"{MODEL_PAGE_CALLBACK}:"):
        raw = data[len(MODEL_PAGE_CALLBACK) + 1 :]
        try:
            page = int(raw)
        except ValueError:
            answer()
            return
        current = _tui_current_model() if tui_session_alive() else ""
        mid = message.get("message_id") if isinstance(message, dict) else None
        if mid:
            try:
                tg(
                    "editMessageReplyMarkup",
                    timeout=10,
                    chat_id=CHAT_ID,
                    message_id=int(mid),
                    reply_markup=model_menu_markup(
                        current, page=page, names=_stored_menu_names(_read_model_store()) or None
                    ),
                )
            except (TypeError, ValueError, Exception) as exc:  # noqa: BLE001
                print(f"{LOG_KEY} model page edit 실패: {exc}", file=sys.stderr)
        answer()
        return
    name = data[len(MODEL_CALLBACK_PREFIX) + 1 :].strip()
    # 버튼 이름만 TUI 에 친다: 지금 목록 + 그 메뉴를 그릴 때 남긴 목록 + 고정·명시 목록.
    allowed = {m.lower() for m in MODEL_MENU}
    allowed |= {m.lower() for m in model_menu_names(refresh=False)}
    allowed |= {m.lower() for m in _stored_menu_names(_read_model_store())}
    if name.lower() not in allowed:
        answer(tr('메뉴에 없는 모델입니다.'))
        return
    ok, msg = tui_select_model(name)
    answer(msg[:180])
    deliver_mesh_event("report" if ok else "error", msg)
    print(f"{LOG_KEY} model 선택 {name}: {msg}", flush=True)


def _read_suggested_store():
    try:
        with open(SUGGESTED_STORE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_suggested_store(store):
    tmp = SUGGESTED_STORE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(store, fh, ensure_ascii=False)
    os.replace(tmp, SUGGESTED_STORE_FILE)


def register_suggested_reply(text):
    """문구를 짧은 id 로 저장한다. Telegram callback_data 는 64바이트 한도.

    빈 문구도 cid 를 준다 — 확인 칩은 유지하되 「이어서 해줘」 기본 주입은 하지 않는다.
    """
    phrase = (text or "").strip()
    store = _read_suggested_store()
    cid = uuid.uuid4().hex[:12]
    store[cid] = {"text": phrase, "ts": time.time()}
    if len(store) > SUGGESTED_STORE_MAX:
        ordered = sorted(store.items(), key=lambda item: float((item[1] or {}).get("ts") or 0))
        for old_id, _ in ordered[: len(store) - SUGGESTED_STORE_MAX]:
            store.pop(old_id, None)
    _write_suggested_store(store)
    return cid


def remember_suggested_message_id(cid, message_id):
    key = str(cid or "")
    if not key or not message_id:
        return
    store = _read_suggested_store()
    rec = store.get(key)
    if not isinstance(rec, dict):
        return
    try:
        rec["message_id"] = int(message_id)
    except (TypeError, ValueError):
        return
    store[key] = rec
    _write_suggested_store(store)


def take_suggested_reply(cid):
    key = str(cid or "")
    if not key:
        return "", None
    store = _read_suggested_store()
    rec = store.pop(key, None)
    if rec is not None:
        _write_suggested_store(store)
    if isinstance(rec, dict):
        mid = rec.get("message_id")
        return str(rec.get("text") or "").strip(), mid
    return str(rec or "").strip(), None


def suggested_confirm_markup(cid, phrase=""):
    """그록과 같이 확인 버튼 1개. phrase 는 콜백 저장용이며 버튼 라벨이 아니다."""
    if not cid:
        return ""
    del phrase  # 표시에 쓰지 않는다. 주입 문구는 register_suggested_reply 가 맡는다.
    return json.dumps(
        {
            "inline_keyboard": [
                [{"text": tr(SUGGESTED_BUTTON_TEXT), "callback_data": f"{SUGGESTED_CALLBACK_PREFIX}:{cid}"}]
            ]
        },
        ensure_ascii=False,
    )


def suggested_sent_markup():
    return json.dumps(
        {
            "inline_keyboard": [
                [{"text": SUGGESTED_SENT_BUTTON_TEXT, "callback_data": SUGGESTED_DONE_CALLBACK}]
            ]
        },
        ensure_ascii=False,
    )


def mark_suggested_pressed(chat_id, message_id):
    if not chat_id or not message_id:
        return
    try:
        res = tg(
            "editMessageReplyMarkup",
            timeout=10,
            chat_id=chat_id,
            message_id=int(message_id),
            reply_markup=suggested_sent_markup(),
        )
        if not res or not res.get("ok"):
            print(f"{LOG_KEY} suggested button mark 실패: {res}", file=sys.stderr)
    except (TypeError, ValueError, Exception) as exc:  # noqa: BLE001
        print(f"{LOG_KEY} suggested button mark 실패: {exc}", file=sys.stderr)


def handle_telegram_callback(callback, update_id=None):
    """추천답변 칩, Approval Run Everything, letter-key 선택, 승인 요청 버튼."""
    cb = callback if isinstance(callback, dict) else {}
    qid = str(cb.get("id") or "")
    message = cb.get("message") if isinstance(cb.get("message"), dict) else {}
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}

    def answer(text=""):
        if not qid:
            return
        params = {"callback_query_id": qid}
        if text:
            params["text"] = text
        tg("answerCallbackQuery", timeout=10, **params)

    sender = cb.get("from") if isinstance(cb.get("from"), dict) else {}
    # Telegram always names the presser. Another user's press is refused (Claude parity).
    if str(chat.get("id")) != str(CHAT_ID) or (sender and str(sender.get("id")) != str(CHAT_ID)):
        answer(tr('이 채팅의 버튼이 아닙니다.'))
        return
    data = str(cb.get("data") or "")
    if data.startswith(f"{REPLY_CARD_PREFIX}:"):
        handle_reply_card_callback(data, answer, message, sender, update_id)
        return
    if data.startswith(f"{STOP_CALLBACK_PREFIX}:"):
        handle_stop_callback(data, answer, message, sender)
        return
    if data.startswith(SEND_NOW_CALLBACK_PREFIX):
        if str((sender or {}).get("id")) != str(CHAT_ID):
            answer(tr('이 채팅의 버튼이 아닙니다.'))
            return
        status, text = press_send_now(data[len(SEND_NOW_CALLBACK_PREFIX):])
        answer("" if status == "sent" else text)
        return
    if data.startswith(f"{MODEL_CALLBACK_PREFIX}:"):
        handle_model_callback(data, answer, message)
        return
    if data.startswith(f"{CHOICE_CALLBACK_PREFIX}:"):
        handle_choice_callback(data, answer, message)
        return
    approval_prefix = f"{APPROVAL_CALLBACK_PREFIX}:"
    if data.startswith(approval_prefix):
        if data == APPROVAL_DONE_CALLBACK:
            answer()
            return
        current = _read_approval_store()
        cid_part, _, option = data[len(approval_prefix) :].partition(":")
        option = option or "all"  # Cards sent before T-261013-036 carried Run Everything only.
        choice = next((opt for opt in APPROVAL_OPTIONS if opt[0] == option), None)
        if not current or cid_part != str(current.get("cid") or ""):
            answer(tr('만료된 승인 버튼입니다.'))
            return
        if choice is None or option not in (current.get("options") or ["all"]):
            answer(tr('이 화면에 없는 선택입니다.'))
            return
        if current.get("handled"):
            answer(tr('이미 처리한 승인 버튼입니다.'))
            return
        if not tui_session_alive():
            clear_approval_store()
            answer(tr('커서 창이 꺼져 있습니다.'))
            return
        screen = _tui_capture_pane()
        signature = _tui_approval_signature(screen)
        if not signature or signature != str(current.get("signature") or ""):
            clear_approval_store()
            answer(tr('승인 화면이 이미 닫혔거나 바뀌었습니다.'))
            return
        with composer_lock():
            if _tui_approval_signature(_tui_capture_pane()) != signature:
                clear_approval_store()
                answer(tr('승인 화면이 이미 닫혔거나 바뀌었습니다.'))
                return
            proc = _tmux("send-keys", "-t", TMUX_PANE, choice[3])
        if getattr(proc, "returncode", 0) not in (0, None):
            answer(tr('승인 키를 넣지 못했습니다.'))
            return
        label = tr(choice[1])
        answer(tr('{v0}을(를) 골랐습니다.', v0=label))
        mark_approval_pressed(
            CHAT_ID,
            message.get("message_id") or current.get("message_id"),
            label,
        )
        current["handled"] = True
        current["handled_at"] = time.time()
        current["choice"] = option
        _write_approval_store(current)
        resolve_question_pin(f"approval:{cid_part}", "answered")
        print(f"{LOG_KEY} approval {option} 선택", flush=True)
        return
    prefix = f"{SUGGESTED_CALLBACK_PREFIX}:"
    if not data.startswith(prefix):
        answer(tr('알 수 없는 버튼입니다.'))
        return
    if data == SUGGESTED_DONE_CALLBACK:
        answer()
        return
    phrase, stored_mid = take_suggested_reply(data[len(prefix) :])
    mid = message.get("message_id") or stored_mid
    if not phrase:
        answer()
        mark_suggested_pressed(CHAT_ID, mid)
        return
    answer()
    mark_suggested_pressed(CHAT_ID, mid)
    inbox_spool(cb.get("id"), "telegram", phrase)
    print(f">>> [{NAME}] 텔레그램 cursor 추천답변칩: {phrase[:80]}", flush=True)
    handle_message_text(phrase, source="telegram")


def split_suggested_reply(text):
    """Split a trailing suggestion marker into (body, suggestion).

    Only a marker at the very end of the answer is a suggestion.
    When CUB_SUGGESTED_REPLY_SPLIT is off, drop the tag and send body only.
    """
    raw = text or ""
    stripped = raw.rstrip()
    if not stripped.endswith(SUGGESTED_CLOSE):
        return raw, ""
    open_at = stripped.rfind(SUGGESTED_OPEN)
    close_at = stripped.rfind(SUGGESTED_CLOSE)
    if open_at < 0 or close_at < 0 or open_at > close_at:
        return raw, ""
    if stripped[close_at + len(SUGGESTED_CLOSE):].strip():
        return raw, ""
    reply = stripped[open_at + len(SUGGESTED_OPEN):close_at].strip()
    body = stripped[:open_at].rstrip()
    if not reply or not body:
        return raw, ""
    if not SUGGESTED_REPLY_SPLIT:
        return body, ""
    return body, reply


COPY_SPLIT_LOG_KEY = "cub_copy_split"


def split_copy_content(text):
    """Public build keeps commands in the prose.

    The maintainer build splits copy-paste bubbles with the shared parser
    from the sister bridge. That file is not in this package, so this public
    copy does not split commands.
    """
    return text or "", []


def _copy_bubble_is_dump(code):
    """세션/TUI 내부 덤프(cub_tui_lane·CONFLICTING·[REDACTED]…)만으로 된 펜스는 버블로 안 보낸다."""
    lines = [ln.strip() for ln in str(code or "").splitlines() if ln.strip()]
    if not lines:
        return True
    return all(
        _PHONE_DUMP_LINE_RE.search(ln) or _PHONE_MARKER_RE.search(ln) for ln in lines
    )


def deliver_cursor_answer(text, task_id=None, final_scope=None):
    """본문 1통 + (있으면) 명령 복붙 버블 N통 + (있으면) 추천답변 버블 1통.

    발신 순서 = grb mirror_answer 와 같다(R-C8 4항): 남은 산문 → 복붙 버블 →
    추천답변 버블. 명령 버블만 telegram_code_entity=True. <추천답변> 마커가
    없는 답에는 추천 문구를 합성하지 않는다(Claude·Grok 동일).
    """
    raw_answer = text
    text = strip_trailing_reasoning(text)
    body, suggested = split_suggested_reply(text)
    if SUGGESTED_REPLY_SPLIT and not suggested:
        body = text or body
    body, copy_bubbles = split_copy_content(body)
    copy_bubbles = [c for c in copy_bubbles if not _copy_bubble_is_dump(c)]
    body = phone_facing_answer(body)
    if not body and not copy_bubbles:
        return {"result": "filtered_empty"}
    bubble = {}
    if body:
        # final_scope = 일기장#턴 — 같은 글의 다른 턴을 mesh 중복 생략이 삼키지 않게 한다.
        scope_kw = {"final_scope": final_scope} if final_scope else {}
        if _HANDOFF_CARD and _HANDOFF_CARD.message_id:
            scope_kw["reply_to_message_id"] = _HANDOFF_CARD.message_id
        else:
            reply_id = _reply_id_for_scope(final_scope)
            if reply_id:
                scope_kw["reply_to_message_id"] = reply_id
        bubble = deliver_mesh_event("final", body, task_id=task_id, **scope_kw)
        if _HANDOFF_CARD and _mesh_delivery_sent(bubble):
            _HANDOFF_CARD.finish("응답 완료")
    for code in copy_bubbles:
        sent = deliver_mesh_event(
            "copy_content", code, task_id=task_id, telegram_code_entity=True
        )
        bubble = bubble or sent
    if not suggested:
        _offer_reply_card_after(raw_answer, body, final_scope, bubble)
        return bubble
    phrase = suggested.strip()
    cid = register_suggested_reply(phrase)
    sent_body = bubble
    bubble = deliver_mesh_event(
        "copy_content",
        phrase,
        task_id=task_id,
        reply_markup=suggested_confirm_markup(cid, phrase),
    )
    remember_suggested_message_id(cid, _first_sent_message_id(bubble))
    _offer_reply_card_after(raw_answer, body, final_scope, sent_body)
    return bubble


_REPLY_REQUEST_RE = re.compile(
    r"(?:"
    r"(?<![\w가-힣])(?:go|고)(?:를|라고)?\s*(?:주시면|주세요|해\s*주시면|라고\s*답해)"
    r"|승인(?:을|를)?\s*(?:해\s*)?(?:주시면|주세요|주실|부탁|바랍니다|요청드립)"
    r"|(?:해|보내|올려|진행해|실행해|배포해|머지해|삭제해|재시작해|적용해|발송해|제출해|눌러)도\s*"
    r"(?:되면\s*(?:알려|말씀)|될까요|되겠습니까|괜찮을까요)"
    r")",
    re.IGNORECASE,
)
_REPLY_QUOTED_RE = re.compile(r'"[^"\n]*"|“[^”\n]*”|「[^」\n]*」|『[^』\n]*』')


def reply_request_sentence(answer) -> str:
    """The answer's own approval/GO question, from its last prose paragraph.

    Quoted mentions, block quotes and descriptions such as 「승인 필요」 do not
    count. Code fences are copy bubbles, so they are not prose.
    """
    if not isinstance(answer, str) or not 1 <= len(answer.strip()) <= 8000:
        return ""
    prose = re.sub(r"(?ms)^\s*(`{3,}|~{3,})[^\n]*\n.*?^\s*\1\s*$", "", answer)
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", prose) if part.strip()]
    if not paragraphs:
        return ""
    tail = paragraphs[-1]
    if any(line.lstrip().startswith((">", "```", "~~~")) for line in tail.splitlines()):
        return ""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?。！？])\s+|\n", tail) if s.strip()]
    for sentence in reversed(sentences[-2:]):
        if _REPLY_REQUEST_RE.search(_REPLY_QUOTED_RE.sub("", sentence)):
            return _turn_mirror.mask_secrets(sentence)[:300]
    return ""


def _reply_card_read():
    try:
        with open(REPLY_CARD_STORE_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _reply_card_write(card):
    tmp = REPLY_CARD_STORE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(card, fh, ensure_ascii=False)
    os.replace(tmp, REPLY_CARD_STORE_FILE)


def _reply_card_sha(text):
    return hashlib.sha256(str(text or "").strip().encode("utf-8")).hexdigest()


def reply_card_markup(token):
    return json.dumps({"inline_keyboard": [[
        {"text": tr("승인"), "callback_data": f"{REPLY_CARD_PREFIX}:{token}:go"},
        {"text": tr("거절"), "callback_data": f"{REPLY_CARD_PREFIX}:{token}:no"},
    ]]}, ensure_ascii=False)


def _reply_card_set_buttons(card, label=""):
    """Replace the card buttons. A failed edit leaves an inert button behind."""
    mid = card.get("message_id")
    if not mid:
        return
    rows = [[{"text": label, "callback_data": REPLY_CARD_DONE_CALLBACK}]] if label else []
    try:
        tg("editMessageReplyMarkup", timeout=10, chat_id=CHAT_ID, message_id=int(mid),
           reply_markup=json.dumps({"inline_keyboard": rows}, ensure_ascii=False))
    except (TypeError, ValueError, Exception) as exc:  # noqa: BLE001
        print(f"{LOG_KEY} reply card markup 실패: {type(exc).__name__}", file=sys.stderr)


def expire_reply_card(reason=""):
    card = _reply_card_read()
    if card.get("status") != "open":
        return False
    card["status"] = "expired"
    card["expired_reason"] = reason
    _reply_card_write(card)
    _reply_card_set_buttons(card)
    return True


def _offer_reply_card_after(raw_answer, prose, final_scope, bubble):
    if not REPLY_CARD_ENABLED or not final_scope or not _mesh_delivery_sent(bubble):
        return False
    try:
        return offer_reply_card(raw_answer, final_scope, prose=prose)
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} reply card 실패: {type(exc).__name__}", file=sys.stderr)
        return False


def offer_reply_card(answer, final_scope, *, prose=None):
    """Send 승인/거절 buttons after the final answer that asks for them.

    answer is the transcript text (the press-time identity check uses it);
    prose is the text the phone showed, where the question is looked up.
    """
    request = reply_request_sentence(answer if prose is None else prose)
    path = str(final_scope or "").rpartition("#")[0]
    if not request or not path:
        return False
    previous = _reply_card_read()
    sha = _reply_card_sha(answer)
    if previous.get("answer_sha") == sha and previous.get("path") == path:
        return False
    expire_reply_card("new final")
    token = uuid.uuid4().hex[:16]
    card = {"token": token, "status": "pending", "path": path, "answer_sha": sha,
            "request": request, "created_at": time.time()}
    _reply_card_write(card)  # Before send: a crash must not produce a second card.
    body = tr("승인 요청") + "\n" + request + "\n\n" + tr("버튼으로 답하거나 직접 답장을 보내 주세요.")
    result = deliver_mesh_event("report", body, reply_markup=reply_card_markup(token))
    message_id = _first_sent_message_id(result, surface="direct")
    card["status"] = "open" if message_id else "unsent"
    card["message_id"] = message_id
    _reply_card_write(card)
    if message_id:
        print(f"{LOG_KEY} reply card 노출", flush=True)
    return bool(message_id)


def _reply_card_still_current(card):
    path = str(card.get("path") or "")
    newest = newest_transcript_path()
    if not path or not newest or str(newest) != path:
        return False
    rows = read_transcript_rows(Path(path))
    texts = assistant_final_texts(rows)
    if not texts or _reply_card_sha(texts[-1]) != card.get("answer_sha"):
        return False
    for row in reversed(rows):
        if row.get("type") == "turn_ended":
            continue
        if row.get("role") not in {"assistant", "user"}:
            continue
        return row.get("role") == "assistant" and not row_has_tool_use(row)
    return False


def handle_reply_card_callback(data, answer, message, sender, update_id=None):
    if data == REPLY_CARD_DONE_CALLBACK:
        answer()
        return
    parts = data.split(":")
    action = parts[2] if len(parts) == 3 else ""
    card = _reply_card_read()
    age = time.time() - float(card.get("created_at") or 0)
    if (card.get("status") != "open" or action not in {"go", "no"}
            or parts[1] != str(card.get("token") or "")
            or str(message.get("message_id")) != str(card.get("message_id"))
            or str((sender or {}).get("id")) != str(CHAT_ID)
            or not 0 <= age < REPLY_CARD_TTL):
        answer(tr("만료됐거나 이미 답한 요청입니다."))
        return
    if (_TUI_JOB_ACTIVE.is_set() or not JOBS.empty() or not tui_session_alive()
            or not _reply_card_still_current(card)):
        expire_reply_card("conversation moved")
        answer(tr("대화가 이미 바뀌었습니다. 필요하면 직접 답장을 보내 주세요."))
        return
    # Persist the one-shot claim before the reply enters the normal queue.
    card["status"] = "claimed"
    _reply_card_write(card)
    if action == "go":
        reply = tr("승인합니다. 위 요청을 그대로 진행해 주세요.")
        label = tr("승인 보냄")
    else:
        reply = tr("거절합니다. 위 요청은 진행하지 마세요.")
        label = tr("거절 보냄")
    prompt = reply + "\n\n" + tr("제가 답한 요청:") + "\n" + str(card.get("request") or "")
    inbox_spool(update_id, "telegram-reply-card", prompt)
    handle_message_text(prompt, source="telegram", meta={"update_id": update_id, "reply_card": card["token"]})
    card["status"] = "answered"
    card["answered_at"] = time.time()
    _reply_card_write(card)
    _reply_card_set_buttons(card, "✅ " + label)
    answer(tr("선택한 답을 커서에 보냈습니다."))
    print(f"{LOG_KEY} reply card {action}", flush=True)


def run_headless(prompt):
    prompt = with_suggested_tail_instruction(prompt)
    cmd = [
        CURSOR_BIN,
        "-p",
        prompt,
        "--output-format",
        "text",
        "--force",
        "--trust",
        "--workspace",
        HOME,
    ]
    if DRY_RUN:
        return f"[dry-run] cursor-agent {prompt[:40]}"
    before = {str(p) for p in _all_transcript_paths()}
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=TUI_WAIT_SEC,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"헤드리스 커서 실행 실패: {exc}"
    finally:
        try:
            remember_headless_transcripts({str(p) for p in _all_transcript_paths()} - before)
        except OSError:
            pass
    out = (proc.stdout or "").strip()
    return out or (proc.stderr or "").strip() or "헤드리스 커서가 빈 답을 냈습니다."


_SEND_NOW_LOCK = threading.Lock()
_SEND_NOW_CARD = None
_SEND_NOW_EMPTY_MARKUP = json.dumps({"inline_keyboard": []}, ensure_ascii=False)


def _send_now_markup(token, count):
    return json.dumps({"inline_keyboard": [[{
        "text": tr("🤖️ 지금 반영 · {count}개", count=count),
        "callback_data": SEND_NOW_CALLBACK_PREFIX + token,
    }]]}, ensure_ascii=False)


def _send_now_body(count):
    return tr("메시지 {count}개가 대기 중입니다. 지금 작업이 끝나면 들어갑니다. "
              "「지금 반영」을 누르면 진행 중인 작업에 바로 넣습니다.", count=count)


def _edit_send_now_card(message_id, text, markup):
    """같은 안내를 고친다. 실패해도 새 말풍선을 만들지 않는다."""
    if not message_id:
        return False
    deliver_mesh_event("report", text, reply_markup=markup,
                       telegram_method="editMessageText", message_id=message_id)
    return True


def offer_send_now_card():
    """작업 중 삽입을 알린다. 같은 안내가 살아 있으면 개수만 올린다 (그록 T-261013-026 동형)."""
    global _SEND_NOW_CARD
    if not SEND_NOW_BUTTON:
        deliver_mesh_event("report", tr("메시지가 대기 중입니다. 지금 작업이 끝나면 들어갑니다."))
        return
    with _SEND_NOW_LOCK:
        card = _SEND_NOW_CARD
        if card and not card.get("pressed") and not card.get("closed"):
            card["count"] = int(card.get("count") or 1) + 1
            card["absent_ticks"] = 0
            snapshot = dict(token=card["token"], count=card["count"], message_id=card.get("message_id"))
            fresh = False
        else:
            token = uuid.uuid4().hex[:16]
            _SEND_NOW_CARD = dict(token=token, count=1, message_id=None, pressed=False,
                                  closed=False, absent_ticks=0)
            snapshot = dict(token=token, count=1, message_id=None)
            fresh = True
    body = _send_now_body(snapshot["count"])
    markup = _send_now_markup(snapshot["token"], snapshot["count"])
    if not fresh:
        _edit_send_now_card(snapshot["message_id"], body, markup)
        return
    result = deliver_mesh_event("report", body, reply_markup=markup)
    mid = _first_sent_message_id(result, surface="direct")
    with _SEND_NOW_LOCK:
        current = _SEND_NOW_CARD
        if not current or current.get("token") != snapshot["token"]:
            return
        current["message_id"] = mid
        count_now = int(current.get("count") or 1)
        done = current.get("pressed") or current.get("closed")
    if mid and count_now != snapshot["count"] and not done:
        _edit_send_now_card(mid, _send_now_body(count_now), _send_now_markup(snapshot["token"], count_now))


def _tui_followups_ready(screen):
    """Cursor holds a queued follow-up and offers 「enter steer」 on an empty composer."""
    low = (screen or "").lower()
    if "follow-ups" not in low or "enter steer" not in low:
        return False
    if SUBMIT_SCREEN_GUARD and _tui_submit_view(screen)[0] == "dialog":
        return False
    if (_tui_pane_shows_approval_overlay(screen) or _tui_pane_shows_choice_menu(screen)
            or _tui_pane_shows_model_picker(screen)):
        return False
    return bool(_TUI_RUNNING_COMPOSE_RE.match(_tui_compose_line(screen)))


def press_send_now(token):
    """대기 상자가 보이고 입력칸이 빌 때만 Enter 를 보낸다. Ctrl+C·Escape 는 쓰지 않는다."""
    with _SEND_NOW_LOCK:
        card = _SEND_NOW_CARD
        if not card or card.get("token") != str(token or "") or card.get("closed"):
            return "unknown", tr("이미 끝난 안내입니다.")
        if card.get("pressed"):
            return "already", tr("지금 반영은 이미 요청했습니다.")
        card["pressed"] = True  # Before any key: a second press never repeats it.
        count = int(card.get("count") or 1)
        mid = card.get("message_id")
    sent = 0
    with composer_lock():
        for _ in range(count):
            if not tui_session_alive() or not _tui_followups_ready(_tui_capture_pane()):
                break
            _tui_send_submit_key()
            sent += 1
            if TUI_SUBMIT_DELAY:
                time.sleep(TUI_SUBMIT_DELAY)
    if sent:
        text = tr("지금 반영을 요청했습니다 ({count}개). 결과는 이어지는 답에서 확인해 주세요.", count=sent)
        status = "sent"
    else:
        text = tr("지금 반영하지 못했습니다. 대기 메시지가 이미 들어갔거나 입력칸이 비어 있지 않습니다.")
        status = "rejected"
    _edit_send_now_card(mid, text, _SEND_NOW_EMPTY_MARKUP)
    print(f"{LOG_KEY} 지금 반영 {status} sent={sent}", flush=True)
    return status, text


def reconcile_send_now_card(screen):
    """버튼을 안 눌러도 대기 상자가 사라지면(턴이 받아 감) 안내를 닫는다."""
    global _SEND_NOW_CARD
    with _SEND_NOW_LOCK:
        card = _SEND_NOW_CARD
        if not card or card.get("pressed") or card.get("closed") or not card.get("message_id"):
            return False
        if "follow-ups" in (screen or "").lower():
            card["absent_ticks"] = 0
            return False
        card["absent_ticks"] = int(card.get("absent_ticks") or 0) + 1
        if card["absent_ticks"] < SEND_NOW_CLOSE_TICKS:
            return False
        card["closed"] = True
        mid, count = card["message_id"], int(card.get("count") or 1)
    _edit_send_now_card(mid, tr("대기하던 메시지 {count}개가 작업에 들어갔습니다.", count=count),
                        _SEND_NOW_EMPTY_MARKUP)
    return True


def maybe_busy_inject_telegram(text, source):
    if not TUI_BUSY_INJECT:
        return False
    if source != "telegram":
        return False
    if not _TUI_JOB_ACTIVE.is_set():
        return False
    path = newest_transcript_path()
    baseline = len(read_transcript_rows(path)) if path else 0
    # T-260914-017: 중지키워드만 Ctrl+C. 일반 follow-up 은 줄서기(interrupt=False).
    stop = is_busy_stop_request(text)
    if _TUI_HELD and not stop:  # queue order
        _tell_dialog_first()
        return False  # 앞서 막힌 글이 아직 안 들어갔다. 앞지르지도, 그 글 뒤에 이어 붙이지도 않는다.
    try:
        _tui_paste(text, interrupt=stop)
    except TuiDialogBlocked as exc:
        if not exc.submitted:
            print(f"{LOG_KEY} busy 삽입 보류 — 큐로 넘김: {exc}", file=sys.stderr)
            _tell_dialog_first()
            return False
        # 제출키는 쳤다. 들어갔는지는 이 글의 잡이 창이 닫힌 뒤에 본다(_tui_settle_submit).
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} busy 삽입 실패 — 큐로 넘김: {exc}", file=sys.stderr)
        return False
    if path:
        _tui_inflight_write(_inflight_payload(path, baseline, source, text))
    print(
        f"{LOG_KEY} busy 중 텔레그램 {'중지 삽입' if stop else '삽입'}",
        file=sys.stderr,
    )
    try:
        # ack 는 mesh 가 노드 이모지(🤖) 단독으로 그려 폰 화면을 가린다 — 글 report 로 (T-261008-008).
        if stop:
            deliver_mesh_event("report", tr('하던 일을 멈추고 방금 메시지를 넣었습니다.'))
        else:
            offer_send_now_card()
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} busy 삽입 ack 실패: {exc}", file=sys.stderr)
    return {"kind": "injected_harvest", "baseline": baseline, "path": str(path or "")}


def process_job(source, text, meta=None):
    if consume_language_command(text):
        return
    if acp_enabled():
        _TUI_JOB_ACTIVE.set()
        try: acp_bridge().run(meta["acp_outbox"])
        finally: _TUI_JOB_ACTIVE.clear()
        return
    with _TUI_ADMISSION_LOCK:
        if _TUI_RESET.is_set():
            return
        if is_awaiting_human() and source != "telegram":
            print(f"{LOG_KEY} /clear 이후 기계 잡 폐기 source={source}", file=sys.stderr)
            return
        health_mark(last_job_started_at=time.time())
        if source == "telegram":
            remember_telegram_origin_prompt(text)
        _TUI_JOB_ACTIVE.set()
    try:
        injected = isinstance(meta, dict) and meta.get("kind") == "injected_harvest"
        submitted_to_tui = injected
        path = Path(meta["path"]) if injected and meta.get("path") else newest_transcript_path()
        baseline = int((meta or {}).get("baseline") or 0) if injected else (
            len(read_transcript_rows(path)) if path else 0
        )
        if path:
            bind_cursor_if_needed(path, baseline if injected else None)
        prior_path = Path(meta["path"]) if injected and meta.get("path") else None
        if injected:
            _tui_settle_submit(text, path)
        if not injected:
            if tui_session_alive():
                prior_path = path
                if path:
                    _tui_inflight_write(_inflight_payload(path, baseline, source, text, prior_path=prior_path))
                try:
                    _tui_paste(text, interrupt=False)
                except TuiDialogBlocked as exc:
                    if not exc.submitted:
                        _tui_inflight_clear()  # 아직 낸 글이 없다. worker_loop 가 대기열에 돌려놓는다.
                        raise
                    _tui_settle_submit(text, path)
                submitted_to_tui = True
                path = resolve_active_transcript_path(prior_path, text) or newest_transcript_path() or path
                # /clear 뒤 새 일기장으로 갈리면 옛 baseline 을 가져가면
                # wait_for_final 이 이미 적힌 답을 못 본다 (live fire 2026-09-01).
                if path and prior_path and str(path) != str(prior_path):
                    if _transcript_mtime_fresh_for_job(path):
                        baseline = 0
                    else:
                        baseline = len(read_transcript_rows(path))
                if path:
                    bind_cursor_if_needed(path, baseline)
                    _tui_inflight_write(
                        _inflight_payload(path, baseline, source, text, prior_path=prior_path)
                    )
            elif TUI_FALLBACK_HEADLESS:
                answer = run_headless(text)
                deliver_cursor_answer(answer)
                _tui_inflight_clear()
                return
            else:
                deliver_mesh_event("error", tui_dead_message())
                _tui_inflight_clear()
                return
        deadline = time.time() + TUI_WAIT_SEC
        gen = _HARVEST_GEN
        answer, path = (
            wait_for_final(
                path,
                baseline,
                deadline,
                gen=gen,
                pasted_text=text,
                prior_path=prior_path,
            )
            if path or submitted_to_tui
            else ("", path)
        )
        delivered = _deliver_job_outcome(path, answer, gen)
        if delivered:
            _tui_inflight_clear()
            return
        if gen != _HARVEST_GEN:
            return
        if path and turn_was_aborted(read_transcript_rows(path)) and _transcript_has_pasted_user(path, text):
            # This job's own turn was aborted. The card already says 중단 with the next action.
            _tui_inflight_clear()
            return
        if path and tui_session_alive() and tail_is_busy(read_transcript_rows(path)):
            # 커서가 아직 그 턴을 돌리는 중이다(하드캡·정체로 대기만 끝남). 헤드리스로
            # 같은 프롬프트를 다시 돌리면 작업자가 둘이 된다 — 대신 알리고, 답은
            # inflight 회수·local mirror 가 턴이 끝난 뒤 배달한다.
            deliver_mesh_event(
                "report",
                tr('커서가 {v0}째 작업 중입니다. 끝나면 답을 이어서 보내 드립니다. 같은 일을 두 번 시키지 않습니다.', v0=_elapsed_words(time.time() - (deadline - TUI_WAIT_SEC))),
            )
            return
        if TUI_FALLBACK_HEADLESS and not injected and not submitted_to_tui:
            answer = run_headless(text)
            if answer:
                if _mesh_delivery_sent(deliver_cursor_answer(answer)):
                    _tui_inflight_clear()
                return
        deliver_mesh_event("error", tr('커서가 답을 남기지 않았습니다. 커서 창을 확인해 주세요.'))
    finally:
        _TUI_JOB_ACTIVE.clear()
        if JOBS.empty():
            typing_off()
        health_mark(last_job_done_at=time.time(), done=1)


NODE_LABELS = {}


def node_label():
    return NODE_LABELS.get(NODE_KEY, NAME)


def start_ready_message():
    return tr('커서 {v0} 브릿지가 켜져 있습니다. 메시지를 보내시면 이 노드의 커서 창에 들어갑니다.', v0=node_label())


def _elapsed_words(seconds):
    seconds = max(0, int(seconds or 0))
    if seconds < 60:
        return tr("{value}초", value=seconds)
    if seconds < 3600:
        return tr("{value}분", value=seconds // 60)
    return tr("{hours}시간 {minutes}분", hours=seconds // 3600, minutes=(seconds % 3600) // 60)


def status_message():
    """/status 한 줄 — clb·crb 와 같은 자리. health 스냅샷을 사람 말로 요약한다."""
    snap = health_snapshot()
    now = time.time()
    tui = tr("살아 있음") if tui_session_alive() else tr("없음")
    busy = tr("일하는 중") if _TUI_JOB_ACTIVE.is_set() else tr("대기")
    last_done = snap.get("last_job_done_at") or 0
    last = tr("{value} 전", value=_elapsed_words(now-last_done)) if last_done else tr("없음")
    return (
        tr('커서 {v0} 브릿지 {v1} · 가동 {v2} · 큐 {v3} · 처리 {v4}/{v5} · 마지막 답 {v6} · TUI 세션 {v7}', v0=node_label(), v1=busy, v2=_elapsed_words(now - snap['started_at']), v3=snap['queue_depth'], v4=snap['done'], v5=snap['enqueued'], v6=last, v7=tui)
    )


def is_status_command(text):
    return slash_token(text) == "/status"


_ACP_BRIDGE = None
_IDE_BRIDGE = None


def ide_bridge():
    global _IDE_BRIDGE
    if _IDE_BRIDGE is None:
        from cursor_ide_bridge import IDEBridge
        _IDE_BRIDGE = IDEBridge(NODE_KEY, deliver_mesh_event, _mesh_delivery_sent, translate=tr)
    return _IDE_BRIDGE


def acp_enabled():
    return os.environ.get("CUB_TRANSPORT", "tui") == "acp"


def ide_enabled():
    return os.environ.get("CUB_TRANSPORT", "tui") == "ide"


def acp_terminal_mirror_loop():
    scheduled = set()
    while True:
        try:
            acp_bridge().sync_terminal()
            for path in acp_bridge().pending():
                if str(path) not in scheduled:
                    scheduled.add(str(path))
                    JOBS.put(("acp-recovery", "", {"acp_outbox": str(path)}))
        except Exception as exc: print(f"{LOG_KEY} ACP terminal mirror: {type(exc).__name__}", file=sys.stderr)
        try:
            sync_question_pins()
        except Exception as exc:  # noqa: BLE001
            print(f"{LOG_KEY} 질문 카드 고정 정리 실패: {type(exc).__name__}", file=sys.stderr)
        time.sleep(3)


def acp_bridge():
    global _ACP_BRIDGE
    if _ACP_BRIDGE is None:
        from cursor_acp_bridge import AcpBridge
        socket_path = os.environ["CUB_ACP_SOCKET"]
        _ACP_BRIDGE = AcpBridge(socket_path, Path(socket_path).parent / "telegram-outbox",
                                deliver_mesh_event, CursorFlowCard, pins=_QuestionPinHooks)
    return _ACP_BRIDGE


def handle_message_text(text, source="telegram", meta=None):
    if consume_language_command(text):
        return
    if ide_enabled() or slash_token(text) == "/ide":
        # Only authenticated human Telegram input may initiate IDE work.
        if source != "telegram" or DRY_RUN:
            return
        token = slash_token(text)
        if token != "/ide":
            if token in ("/start", "/ping", "/status"):
                text = "/ide status"
            elif token in ("/stop", "/result"):
                text = "/ide " + text.strip()[1:]
            elif token:
                deliver_mesh_event("report", tr("IDE는 요청마다 새 대화를 만듭니다. 일반 지시 또는 /ide status · /ide stop <요청ID> · /ide result <요청ID>를 사용하세요."))
                return
            else:
                text = "/ide " + text
        try:
            ide_bridge().handle(text, (meta or {}).get("update_id"))
        except Exception:
            deliver_mesh_event("error", tr("IDE 요청을 처리하지 못했습니다. 연결·요청ID를 확인하세요. 자동 재전송하지 않습니다."))
        return
    if acp_enabled():
        if is_awaiting_human():
            if source == "telegram" and not text.strip().startswith("/"):
                clear_awaiting_human()
            elif source != "telegram":
                return
        if text.strip().startswith("/"):
            def control():
                try: acp_bridge().control(text)
                except Exception as exc: deliver_mesh_event("error", "ACP: " + str(exc))
            threading.Thread(target=control, daemon=True).start()
        else:
            acp_bridge().prepare(text, (meta or {}).get("update_id"))
        return
    with _TUI_ADMISSION_LOCK:
        return _handle_message_text_locked(text, source, meta)


def _handle_message_text_locked(text, source="telegram", meta=None):
    global _HARVEST_GEN
    token = (text or "").strip()
    if token.lower() in ("/start", "/ping"):
        # Keep the translated status visible; the mesh ack lane only shows a receipt.
        deliver_mesh_event("report", start_ready_message())
        return
    if is_status_command(text):
        # 상태 한 줄은 본문이 보여야 하므로 report (grb 진행/박힘 경보와 같은 kind).
        deliver_mesh_event("report", status_message())
        return
    if is_model_command(text):
        handle_model_command(text)
        return
    if slash_token(text) in TUI_RESET_TOKENS:
        handle_tui_reset(source)
        return
    if is_context_command(text):
        handle_context_command(source)
        return
    if is_awaiting_human():
        if source == "telegram" and not slash_token(text):
            clear_awaiting_human()
        else:
            print(f"{LOG_KEY} /clear 이후 기계 주입 폐기 source={source}", file=sys.stderr)
            return
    typing_on()
    reason = "new"
    if source == "telegram" and TUI_BUSY_INJECT and _TUI_JOB_ACTIVE.is_set():
        reason = "stop" if is_busy_stop_request(text) else "followup"
    _HARVEST_GEN += 1
    _GEN_REASON[_HARVEST_GEN] = reason
    for old_gen in [g for g in _GEN_REASON if g < _HARVEST_GEN - 16]:
        _GEN_REASON.pop(old_gen, None)
    if source == "telegram":
        if not (meta or {}).get("reply_card"):
            # A typed reply answers the request itself; the old buttons go away.
            expire_reply_card("human reply")
        remember_telegram_origin_prompt(text, (meta or {}).get("message_id"))
        # T-260914-021: 주입 즉시 Codex식 받은 지시 카드 (busy/idle 공통).
        emit_received_directive_card(text)
    busy = maybe_busy_inject_telegram(text, source)
    if busy:
        JOBS.put((source, text, busy))
        health_mark(last_enqueue_at=time.time(), enqueued=1)
        return
    JOBS.put((source, text, meta))
    health_mark(last_enqueue_at=time.time(), enqueued=1)


def _relay_after_job_failure(exc):
    """Recover unacknowledged finals without touching an Approval overlay."""
    print(f"{LOG_KEY} job 실패: {exc}", file=sys.stderr)
    harvested = 0
    try:
        path = newest_transcript_path()
        if path:
            harvested = harvest_orphaned_finals(path)
    except Exception as recovery_exc:
        print(f"{LOG_KEY} failure harvest: {type(recovery_exc).__name__}", file=sys.stderr)
    if isinstance(exc, TuiDialogBlocked):
        _tell_dialog_first()  # The text is back in the queue; do not ask for a resend.
        return harvested
    blocked_by_prompt = "승인 대기" in str(exc) or "키 주입 금지" in str(exc) or "선택 대기" in str(exc)
    if blocked_by_prompt:
        # No key reached the screen. Say so once; the user decides when to resend.
        try:
            deliver_mesh_event("report", tr(BLOCKED_BY_PROMPT_NOTICE))
        except Exception:
            pass
    if harvested:
        return harvested
    if blocked_by_prompt:
        return 0
    try:
        deliver_mesh_event("error", tr('커서 브릿지 잡 실패: {v0}', v0=exc))
    except Exception:
        pass
    return 0


def _requeue_front(job):
    """막힌 글을 대기열 맨 앞에 돌려놓는다. 뒤에 온 글이 앞지르지 않고, /clear 는 다른 대기 글처럼 버린다."""
    with JOBS.mutex:
        JOBS.queue.appendleft(job)
        JOBS.unfinished_tasks += 1
        JOBS.not_empty.notify()
    health_mark(last_enqueue_at=time.time(), enqueued=1)


def worker_loop():
    while True:
        source, text, meta = JOBS.get()
        held = False
        try:
            process_job(source, text, meta)
        except TuiDialogBlocked as exc:  # hold the text
            held = True
            _requeue_front((source, text, meta))
            _relay_after_job_failure(exc)
        except Exception as exc:  # noqa: BLE001
            _relay_after_job_failure(exc)
        finally:
            JOBS.task_done()
        if held:
            _hold_until_dialog_closes(JOBS.empty)


def safe_filename_part(value):
    cleaned = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "-" for ch in str(value or ""))
    return cleaned.strip("-")[:80] or "file"


def suffix_from_metadata(file_name="", mime_type="", default=".bin"):
    suffix = os.path.splitext(file_name or "")[1].lower()
    if suffix:
        return suffix
    guessed = mimetypes.guess_extension(mime_type or "")
    return guessed.lower() if guessed else default


def format_metadata(metadata):
    parts = []
    for key, value in (metadata or {}).items():
        if value in (None, "", [], {}):
            continue
        parts.append(f"{key}={value}")
    return "; ".join(parts)


def media_output_dir():
    return env("CUB_MEDIA_DIR") or os.path.join(STATE_DIR, "cursor-telegram-bridge-media", NAME)


def image_prompt_text(caption_text, image_path, metadata):
    lines = [
        "[Telegram image received]",
        f"local_path: {image_path}",
    ]
    if caption_text:
        lines.append(f"caption: {caption_text}")
    metadata_line = format_metadata(metadata)
    if metadata_line:
        lines.append(f"metadata: {metadata_line}")
    lines.extend(
        [
            "",
            "Open the local image path, inspect it, and answer the Telegram user in Korean. "
            "Keep the answer concise and useful.",
        ]
    )
    return "\n".join(lines)


def download_file(file_id, output_dir, name_hint, default_suffix=".bin", allowed_extensions=None):
    """Telegram getFile → 로컬 저장. 그록/클로드 브릿지와 같은 청크·재시도 계약."""
    if DRY_RUN or not TOKEN:
        raise RuntimeError("image download blocked in dry-run")
    payload = tg("getFile", file_id=file_id, timeout=15)
    if not payload or not payload.get("ok") or not isinstance(payload.get("result"), dict):
        raise RuntimeError("Telegram getFile failed")
    file_path = str(payload["result"].get("file_path") or "")
    if not file_path:
        raise RuntimeError("Telegram getFile returned empty file_path")

    suffix = os.path.splitext(file_path)[1].lower() or default_suffix
    if allowed_extensions is not None and suffix not in allowed_extensions:
        suffix = default_suffix
    os.makedirs(output_dir, exist_ok=True)
    output_path = os.path.join(output_dir, f"{safe_filename_part(name_hint)}{suffix}")

    quoted_path = urllib.parse.quote(file_path, safe="/")
    request = urllib.request.Request(f"https://api.telegram.org/file/bot{TOKEN}/{quoted_path}")
    last_err = None
    for attempt in range(3):
        try:
            buf = bytearray()
            with urllib.request.urlopen(request, timeout=DOWNLOAD_ATTEMPT_TIMEOUT) as response:
                while True:
                    chunk = response.read(1 << 16)
                    if not chunk:
                        break
                    buf.extend(chunk)
            with open(output_path, "wb") as fh:
                fh.write(bytes(buf))
            return output_path
        except (OSError, http.client.HTTPException) as err:
            last_err = err
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"file download failed after 3 attempts: {last_err}")


def _pick_largest_photo(photos):
    candidates = [item for item in photos if isinstance(item, dict) and item.get("file_id")]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda item: (
            int(item.get("file_size") or 0),
            int(item.get("width") or 0) * int(item.get("height") or 0),
        ),
    )


AUDIO_EXTENSIONS = {".ogg", ".oga", ".opus", ".mp3", ".m4a", ".aac", ".wav", ".flac", ".weba"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}
LOCATION_PROMPT_PREFIX = "[위치공유]"
# T-261013-036: Claude parity. Voice, audio, video, files and locations reach the
# model with a local path; other messages without text get a short notice.
LOCATION_PROMPT_ENABLED = bool_env("CUB_LOCATION_PROMPT", True)
NO_TEXT_NOTICE = "처리할 텍스트나 media caption이 없습니다."


def _media_notice(text):
    """A media message that cannot be used must not vanish silently."""
    try:
        deliver_mesh_event("report", text)
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} media 안내 실패: {type(exc).__name__}", file=sys.stderr)


def _media_error_text(exc):
    return _turn_mirror.mask_secrets(str(exc) or type(exc).__name__)[:160]


def audio_prompt_text(media_kind, caption_text, media_path, metadata):
    lines = ["[Telegram audio received]", f"local_path: {media_path}", f"media_kind: {media_kind}"]
    if caption_text:
        lines.append(f"caption: {caption_text}")
    metadata_line = format_metadata(metadata)
    if metadata_line:
        lines.append(f"metadata: {metadata_line}")
    lines.extend([
        "",
        "transcript_status: not_available",
        "",
        "Answer the Telegram user in Korean. If a local transcription tool such as whisper-cli "
        "is available, transcribe the local file first. Do not use a paid transcription API. "
        "Otherwise say the audio file was received and ask for text.",
    ])
    return "\n".join(lines)


def video_prompt_text(media_kind, caption_text, media_path, metadata, thumbnail_path):
    lines = ["[Telegram video received]", f"local_path: {media_path}", f"media_kind: {media_kind}"]
    if thumbnail_path:
        lines.append(f"thumbnail_path: {thumbnail_path}")
    if caption_text:
        lines.append(f"caption: {caption_text}")
    metadata_line = format_metadata(metadata)
    if metadata_line:
        lines.append(f"metadata: {metadata_line}")
    lines.extend([
        "",
        "Open thumbnail_path with the local image tool if present. Answer the Telegram user "
        "in Korean based on the local video path, thumbnail, caption and metadata. "
        "If the video cannot be inspected directly, state that limitation briefly.",
    ])
    return "\n".join(lines)


def document_prompt_text(caption_text, media_path, metadata):
    lines = ["[Telegram file received]", f"local_path: {media_path}", "media_kind: document"]
    if caption_text:
        lines.append(f"caption: {caption_text}")
    metadata_line = format_metadata(metadata)
    if metadata_line:
        lines.append(f"metadata: {metadata_line}")
    lines.extend([
        "",
        "Answer the Telegram user in Korean. Use the local_path and metadata above. "
        "If the file cannot be inspected directly, say that the file was received and "
        "ask for the specific action needed.",
    ])
    return "\n".join(lines)


def _location_coordinate(value, minimum, maximum):
    if isinstance(value, bool):
        return ""
    try:
        coordinate = float(value)
    except (TypeError, ValueError):
        return ""
    if coordinate != coordinate or not minimum <= coordinate <= maximum:
        return ""
    formatted = f"{coordinate:.8f}".rstrip("0").rstrip(".")
    return "0" if formatted == "-0" else formatted


def location_prompt_text(message):
    venue = message.get("venue") if isinstance(message.get("venue"), dict) else None
    location = venue.get("location") if venue else message.get("location")
    if not isinstance(location, dict):
        return ""
    latitude = _location_coordinate(location.get("latitude"), -90.0, 90.0)
    longitude = _location_coordinate(location.get("longitude"), -180.0, 180.0)
    if not latitude or not longitude:
        return ""
    details = [f"{LOCATION_PROMPT_PREFIX} 위도 {latitude}, 경도 {longitude}"]
    if venue:
        title = " ".join(str(venue.get("title") or "").split())[:200]
        address = " ".join(str(venue.get("address") or "").split())[:400]
        if title:
            details.append(f"장소: {title}")
        if address:
            details.append(f"주소: {address}")
    return " · ".join(details) + "\n이 위치 근처의 맛집을 추천해줘."


def _download_thumbnail(media, dest, update_id):
    thumbnail = media.get("thumbnail") or media.get("thumb")
    if not isinstance(thumbnail, dict) or not thumbnail.get("file_id"):
        return None
    try:
        return download_file(
            str(thumbnail["file_id"]), dest,
            f"telegram-video-thumb-{update_id}-{thumbnail.get('file_unique_id') or thumbnail.get('file_id')}",
            default_suffix=".jpg", allowed_extensions=IMAGE_EXTENSIONS,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} thumbnail download 실패: {type(exc).__name__}", file=sys.stderr)
        return None


def prompt_from_telegram_message(message, update_id):
    """글이면 본문, 사진·음성·영상·파일이면 로컬 경로 프롬프트, 위치면 좌표 (클로드 동형)."""
    raw_text = message.get("text")
    if isinstance(raw_text, str) and raw_text.strip():
        return raw_text.strip()

    caption = message.get("caption")
    caption_text = caption.strip() if isinstance(caption, str) else ""
    dest = media_output_dir()
    document = message.get("document") if isinstance(message.get("document"), dict) else None

    try:
        photos = message.get("photo")
        if isinstance(photos, list) and photos:
            photo = _pick_largest_photo(photos)
            if photo:
                name_hint = f"telegram-{update_id}-{photo.get('file_unique_id') or photo.get('file_id')}"
                image_path = download_file(
                    str(photo["file_id"]),
                    dest,
                    name_hint,
                    default_suffix=".jpg",
                    allowed_extensions=IMAGE_EXTENSIONS,
                )
                return image_prompt_text(
                    caption_text,
                    image_path,
                    {
                        "width": photo.get("width"),
                        "height": photo.get("height"),
                        "file_size": photo.get("file_size"),
                    },
                )

        if document and str(document.get("mime_type") or "").startswith("image/"):
            file_id = str(document.get("file_id") or "")
            if file_id:
                name_hint = f"telegram-{update_id}-{document.get('file_unique_id') or file_id}"
                default_suffix = suffix_from_metadata(
                    str(document.get("file_name") or ""),
                    str(document.get("mime_type") or ""),
                    ".jpg",
                )
                image_path = download_file(
                    file_id,
                    dest,
                    name_hint,
                    default_suffix=default_suffix,
                    allowed_extensions=IMAGE_EXTENSIONS,
                )
                return image_prompt_text(
                    caption_text,
                    image_path,
                    {
                        "mime_type": document.get("mime_type"),
                        "file_name": document.get("file_name"),
                        "file_size": document.get("file_size"),
                    },
                )

        audio, audio_kind = None, ""
        for key in ("voice", "audio"):
            candidate = message.get(key)
            if isinstance(candidate, dict) and candidate.get("file_id"):
                audio, audio_kind = candidate, key
                break
        if audio is None and document and document.get("file_id"):
            name = str(document.get("file_name") or "")
            if (str(document.get("mime_type") or "").startswith("audio/")
                    or os.path.splitext(name)[1].lower() in AUDIO_EXTENSIONS):
                audio, audio_kind = document, "audio_document"
        if audio is not None:
            file_id = str(audio.get("file_id") or "")
            media_path = download_file(
                file_id, dest, f"telegram-{update_id}-{audio.get('file_unique_id') or file_id}",
                default_suffix=suffix_from_metadata(
                    str(audio.get("file_name") or ""), str(audio.get("mime_type") or ""),
                    ".ogg" if audio_kind == "voice" else ".mp3"),
                allowed_extensions=AUDIO_EXTENSIONS,
            )
            return audio_prompt_text(audio_kind, caption_text, media_path, {
                "duration": audio.get("duration"), "mime_type": audio.get("mime_type"),
                "file_name": audio.get("file_name"), "title": audio.get("title"),
                "performer": audio.get("performer"), "file_size": audio.get("file_size"),
            })

        video, video_kind = None, ""
        for key in ("video", "video_note", "animation"):
            candidate = message.get(key)
            if isinstance(candidate, dict) and candidate.get("file_id"):
                video, video_kind = candidate, key
                break
        if video is None and document and document.get("file_id"):
            name = str(document.get("file_name") or "")
            if (str(document.get("mime_type") or "").startswith("video/")
                    or os.path.splitext(name)[1].lower() in VIDEO_EXTENSIONS):
                video, video_kind = document, "video_document"
        if video is not None:
            file_id = str(video.get("file_id") or "")
            media_path = download_file(
                file_id, dest, f"telegram-{update_id}-{video.get('file_unique_id') or file_id}",
                default_suffix=suffix_from_metadata(
                    str(video.get("file_name") or ""), str(video.get("mime_type") or ""), ".mp4"),
                allowed_extensions=VIDEO_EXTENSIONS,
            )
            thumbnail_path = _download_thumbnail(video, dest, update_id)
            return video_prompt_text(video_kind, caption_text, media_path, {
                "duration": video.get("duration"), "mime_type": video.get("mime_type"),
                "file_name": video.get("file_name"),
                "width": video.get("width") or video.get("length"),
                "height": video.get("height") or video.get("length"),
                "file_size": video.get("file_size"),
            }, thumbnail_path)

        if document and document.get("file_id"):
            file_id = str(document.get("file_id") or "")
            media_path = download_file(
                file_id, dest, f"telegram-{update_id}-{document.get('file_unique_id') or file_id}",
                default_suffix=suffix_from_metadata(
                    str(document.get("file_name") or ""), str(document.get("mime_type") or ""), ".bin"),
            )
            return document_prompt_text(caption_text, media_path, {
                "mime_type": document.get("mime_type"),
                "file_name": document.get("file_name"),
                "file_size": document.get("file_size"),
            })
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} media download 실패: {type(exc).__name__}", file=sys.stderr)
        if caption_text:
            _media_notice(tr('media 처리 실패: {v0}. caption만 전달합니다.', v0=_media_error_text(exc)))
            return caption_text
        _media_notice(tr('media 처리 실패: {v0}. 다시 보내주시면 재시도합니다.', v0=_media_error_text(exc)))
        return ""

    if isinstance(message.get("location"), dict) or isinstance(message.get("venue"), dict):
        if not LOCATION_PROMPT_ENABLED:
            _media_notice(tr('위치 공유 처리가 꺼져 있습니다 (CUB_LOCATION_PROMPT=0).'))
            return ""
        prompt = location_prompt_text(message)
        if prompt:
            return prompt

    if caption_text:
        return caption_text
    if any(key in message for key in ("sticker", "contact", "poll", "dice", "game", "location", "venue", "story")):
        _media_notice(tr(NO_TEXT_NOTICE))
    return ""


def telegram_prompt_from_update(upd):
    # edited_message 는 같은 글을 두 번 붙이는 길이 된다. 원문 message 만 받는다.
    msg = upd.get("message")
    if not msg:
        return ""
    if str(msg.get("chat", {}).get("id")) != str(CHAT_ID):
        return ""
    return prompt_from_telegram_message(msg, upd.get("update_id"))


def drain_pending_updates():
    """첫 기동에서 쌓인 getUpdates 를 처리하지 않고 버린다.

    봇 생성·BotFather 확인 중에 들어온 글을 브릿지가 켜지는 순간 TUI 에
    다시 붙이면 안 된다. offset 파일이 이미 있으면 그대로 이어간다.
    """
    if DRY_RUN:
        return
    existing = _read(OFFSET_FILE)
    if existing.isdigit():
        return
    res = tg("getUpdates", timeout=5)
    last = 0
    for upd in res.get("result") or []:
        try:
            last = max(last, int(upd.get("update_id") or 0))
        except (TypeError, ValueError):
            continue
    if last:
        _write(OFFSET_FILE, last + 1)


def handle_ide_callback(callback):
    message = callback.get("message") or {}
    allowed = str((message.get("chat") or {}).get("id")) == str(CHAT_ID)
    allowed = allowed and str((callback.get("from") or {}).get("id")) == str(CHAT_ID)
    notice = tr('요청이 만료됐거나 처리되지 않았습니다.')
    if allowed and not DRY_RUN and str(callback.get("data", "")).startswith("ide:stop:"):
        try:
            notice = ide_bridge().callback(callback["data"], message.get("message_id"))
        except Exception:
            pass
    tg("answerCallbackQuery", callback_query_id=callback.get("id"), text=notice)


def telegram_poller():
    offset = _read(OFFSET_FILE)
    offset = int(offset) if offset.isdigit() else 0
    while True:
        res = tg(
            "getUpdates",
            offset=offset,
            timeout=GETUPDATES_LONG_POLL_SEC,
            long_poll_timeout=GETUPDATES_LONG_POLL_SEC,
        )
        if not res or not res.get("ok"):
            if _FLOOD_GATE_KEYS and res and res.get("error_code") == 429:
                _poll_flood_wait(res.get("retry_after") or 0)
                continue
            _record_poll_failure()
            continue
        _record_poll_success()
        for upd in res.get("result", []):
            try:
                callback = upd.get("callback_query")
                if callback:
                    if ide_enabled() or str(callback.get("data", "")).startswith("ide:stop:"):
                        handle_ide_callback(callback)
                    elif acp_enabled():
                        allowed = str((callback.get("message") or {}).get("chat", {}).get("id")) == str(CHAT_ID)
                        allowed = allowed and str((callback.get("from") or {}).get("id")) == str(CHAT_ID)
                        notice = tr('이 버튼은 현재 ACP 요청에 사용할 수 없습니다.')
                        if allowed and str(callback.get("data", "")).startswith("acp:"):
                            try:
                                acp_bridge().callback(callback["data"])
                                notice = tr('선택을 전달했습니다.')
                            except Exception:
                                notice = tr('요청이 만료됐거나 처리되지 않았습니다.')
                        tg("answerCallbackQuery", callback_query_id=callback.get("id"), text=notice)
                    else:
                        handle_telegram_callback(callback, upd.get("update_id"))
                    continue
                text = telegram_prompt_from_update(upd)
                if not text:
                    continue
                if consume_language_command(text):
                    continue
                inbox_spool(upd.get("update_id"), "telegram", text)
                preview = text.splitlines()[0][:80]
                print(f">>> [{NAME}] 텔레그램 cursor: {preview}", flush=True)
                handle_message_text(text, source="telegram", meta={
                    "update_id": upd.get("update_id"),
                    "message_id": (upd.get("message") or {}).get("message_id"),
                })
            except Exception as exc:  # noqa: BLE001
                print(f"telegram update 처리 실패: {exc}", file=sys.stderr)
            finally:
                offset = upd["update_id"] + 1
                _write(OFFSET_FILE, offset)


def send_typing_now():
    if DRY_RUN or not API:
        return {"ok": True, "result": "dry_run"}
    res = tg("sendChatAction", timeout=5, chat_id=CHAT_ID, action="typing")
    if not res.get("ok") and flood_gate_remaining() <= 0:  # 쿨다운 중 버림은 tg() 가 1분에 1줄만 적는다
        desc = str(res.get("description") or res.get("error") or "")[:80]
        print(f"{LOG_KEY} typing 실패 ok={res.get('ok')} {desc}", file=sys.stderr)
    return res


def typing_on():
    _TYPING_ACTIVE.set()
    send_typing_now()


def typing_off():
    _TYPING_ACTIVE.clear()


def typing_should_send():
    """잡이 살아 있거나, 잡은 닫혔어도 커서 턴이 아직 도는 중이면 「입력 중…」 유지."""
    return _TYPING_ACTIVE.is_set() or _TUI_JOB_ACTIVE.is_set() or _TUI_TURN_BUSY.is_set()


def typing_loop():
    while True:
        if typing_should_send() and not DRY_RUN:
            send_typing_now()
        time.sleep(4)


def main():
    if os.environ.get("CUB_TRANSPORT", "tui") != "tui":
        sys.exit("Public bridge supports only CUB_TRANSPORT=tui; IDE/ACP adapters are not bundled.")
    print(
        f"{LOG_KEY} start name={NAME} node={NODE_KEY} session={TMUX_SESSION} "
        f"dry={int(DRY_RUN)} mirror={int(TUI_MIRROR_LOCAL)} "
        f"approval={int(APPROVAL_SURFACE_ENABLED)}",
        flush=True,
    )
    global _WORKER_THREAD
    # T-261206-147: 429 공유 쿨다운. CURSOR_BRIDGE_FLOOD_GATE=0 이면 켜지지 않는다(예전 동작).
    if not DRY_RUN:
        enable_shared_flood_gate()
    _WORKER_THREAD = threading.Thread(target=worker_loop, name="cub-worker", daemon=True)
    _WORKER_THREAD.start()
    health_mark(worker_alive=True)
    threading.Thread(target=health_ticker, name="cub-health", daemon=True).start()
    threading.Thread(target=typing_loop, name="cub-typing", daemon=True).start()
    if TUI_MIRROR_LOCAL and not acp_enabled() and not ide_enabled():
        threading.Thread(target=tui_local_mirror_ticker, name="cub-tui-mirror", daemon=True).start()
    if APPROVAL_SURFACE_ENABLED and not acp_enabled() and not ide_enabled():
        threading.Thread(
            target=approval_surface_ticker,
            name="cub-approval-surface",
            daemon=True,
        ).start()
    if DRY_RUN:
        return
    drain_pending_updates()
    if ide_enabled():
        telegram_poller()
        return
    if acp_enabled():
        threading.Thread(target=acp_terminal_mirror_loop, daemon=True).start()
        telegram_poller()
        return
    # T-261116-006: /model 버튼 목록 캐시가 없거나 낡았으면 뒤 스레드로 미리 받아 둔다(기다리지 않는다).
    model_menu_names()
    if os.environ.get('AGENT_CONTROL_ENABLED') == '1':
        try:
            from agent_control_adapters import start_control
            start_control(NODE_KEY, 'cursor', module=globals())
        except ImportError:
            print('[agent-control] optional module unavailable; bridge preserved', file=sys.stderr)
    # inflight 회수는 턴이 끝날 때까지 기다린다(연장 포함 최대 TUI_WAIT_MAX_SEC). 메인 스레드에서
    # 돌리면 그동안 getUpdates 가 멈춰 폰에서 /status 조차 안 먹는다 → 스레드로 뺀다.
    # 회수 중엔 _TUI_JOB_ACTIVE 가 켜져 있어 새 텔레그램 글은 평소처럼 busy-inject(follow-up) 로 간다.
    threading.Thread(
        target=_recover_inflight_guarded, name="cub-inflight-recover", daemon=True
    ).start()
    try:
        harvest_orphaned_finals(newest_transcript_path())
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} 기동 회수 실패: {exc}", file=sys.stderr)
    telegram_poller()


def _recover_inflight_guarded():
    try:
        recover_inflight_on_startup()
    except Exception as exc:  # noqa: BLE001
        print(f"{LOG_KEY} inflight 회수 스레드 실패: {exc}", file=sys.stderr)


if __name__ == "__main__":
    main()
