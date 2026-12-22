import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import requests
import streamlit as st

st.set_page_config(page_title="CR 리더보드 AI 의심 계정 조회", layout="wide")

KST = timezone(timedelta(hours=9))
DATA_DIR = Path(__file__).parent / "data"
LEADERBOARD_PATH = DATA_DIR / "leaderboard.json"
SUSPECTS_PATH = DATA_DIR / "suspects.json"
PROFILE_CACHE_PATH = DATA_DIR / "profile_cache.json"

DEFAULT_BASE_URL = "https://proxy.royaleapi.dev/v1"
LEADERBOARD_LIMIT = 200
SUSPECT_SAVE_THRESHOLD = 1000
LIVE_CACHE_TTL_SEC = 90
NORMAL_CACHE_TTL_HOURS = 24
EARLY_MONTH_TTL_HOURS = 6
MAX_WORKERS = 5
REQUEST_DELAY = 0.04

_thread_local = threading.local()


def get_thread_session(token: str) -> requests.Session:
    session = getattr(_thread_local, "session", None)
    if session is None or getattr(_thread_local, "token", None) != token:
        session = requests.Session()
        session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        })
        _thread_local.session = session
        _thread_local.token = token
    return session


def api_get_live(
    base_url: str,
    token: str,
    path: str,
    params: dict | None = None,
    retries: int = 2,
):
    session = get_thread_session(token)
    url = f"{base_url}{path}"
    last_err = None
    for attempt in range(retries):
        try:
            res = session.get(url, params=params, timeout=12)
            if res.status_code == 200:
                return res.json(), "ok", None
            if res.status_code == 404:
                return None, "not_found", f"HTTP 404"
            if res.status_code == 429:
                wait = min(2 * (attempt + 1), 6)
                time.sleep(wait)
                last_err = "HTTP 429"
                continue
            last_err = f"HTTP {res.status_code}"
            if 500 <= res.status_code < 600:
                time.sleep(1.0)
                continue
            break
        except requests.RequestException as e:
            last_err = str(e)
            time.sleep(0.8)
    return None, "error", last_err or "요청 실패"


@st.cache_data(ttl=300)
def _load_json_cached(path_str: str, mtime_ns: int) -> dict:
    return json.loads(Path(path_str).read_text(encoding="utf-8"))


def load_json_file(path_str: str) -> dict | None:
    path = Path(path_str)
    if not path.exists():
        return None
    try:
        return _load_json_cached(path_str, path.stat().st_mtime_ns)
    except Exception:
        return None


def parse_iso_to_ts(raw: str | None) -> int:
    if not raw:
        return 0
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except Exception:
        return 0


def parse_best_stats(profile: dict) -> dict:
    ranks = []
    for k in ("bestPathOfLegendSeasonResult", "lastPathOfLegendSeasonResult"):
        r = (profile.get(k) or {}).get("rank")
        if isinstance(r, int) and r > 0:
            ranks.append((r, 0, "현"))
    ls = profile.get("leagueStatistics") or {}
    for k in ("bestSeason", "previousSeason"):
        r = (ls.get(k) or {}).get("rank")
        if isinstance(r, int) and r > 0:
            ranks.append((r, 1, "구"))

    if ranks:
        ranks.sort(key=lambda x: (x[0], x[1]))
        best_rank_num, _, best_rank_source = ranks[0]
    else:
        best_rank_num = None
        best_rank_source = "없음"

    scores = [
        (profile.get(k) or {}).get("trophies")
        for k in ("bestPathOfLegendSeasonResult", "lastPathOfLegendSeasonResult")
        if isinstance((profile.get(k) or {}).get("trophies"), int)
        and (profile.get(k) or {}).get("trophies") > 0
    ]
    if scores:
        best_score = str(max(scores))
    else:
        leagues = [
            (profile.get(k) or {}).get("leagueNumber")
            for k in ("bestPathOfLegendSeasonResult", "lastPathOfLegendSeasonResult")
            if isinstance((profile.get(k) or {}).get("leagueNumber"), int)
        ]
        if leagues:
            best_score = f"League {max(leagues)}"
        else:
            leg = (ls.get("bestSeason") or {}).get("trophies")
            best_score = f"{leg:,}(구)" if isinstance(leg, int) and leg > 0 else "-"

    return {
        "best_rank_num": best_rank_num,
        "best_rank_source": best_rank_source,
        "best_score": best_score,
    }


@st.cache_resource
def get_shared_profile_cache() -> dict:
    return {"lock": threading.Lock(), "data": {}, "seeded": False}


def seed_profile_cache_if_needed(shared: dict, now_ts: int):
    with shared["lock"]:
        if shared["seeded"]:
            return
        cache = shared["data"]

        # 1) data/profile_cache.json 시딩
        pc = load_json_file(str(PROFILE_CACHE_PATH))
        if isinstance(pc, dict):
            for tag, entry in pc.items():
                if isinstance(entry, dict) and entry.get("checked_ts"):
                    cache[tag] = entry

        # 2) data/leaderboard.json으로 누락 항목 보완
        lb = load_json_file(str(LEADERBOARD_PATH))
        if isinstance(lb, dict):
            meta_utc = (lb.get("meta") or {}).get("updated_at_utc")
            seeded_ts = parse_iso_to_ts(meta_utc) or now_ts
            seeded_ym = datetime.fromtimestamp(seeded_ts, tz=timezone.utc).strftime("%Y-%m")
            for p in lb.get("players", []):
                tag = p.get("tag")
                if not tag or not p.get("profile_ok", False):
                    continue
                if tag not in cache:
                    cache[tag] = {
                        "best_rank_num": p.get("best_rank_num"),
                        "best_rank_source": p.get("best_rank_source", "없음"),
                        "best_score": p.get("best_score", "-"),
                        "checked_ts": seeded_ts,
                        "checked_ym": seeded_ym,
                    }

        shared["seeded"] = True


def should_refresh_profile(cache_entry: dict | None, now_dt: datetime, now_ts: int) -> bool:
    if not isinstance(cache_entry, dict):
        return True
    best_rank_num = cache_entry.get("best_rank_num")
    if best_rank_num is None or best_rank_num > SUSPECT_SAVE_THRESHOLD:
        return True
    checked_ts = int(cache_entry.get("checked_ts") or 0)
    if checked_ts <= 0:
        return True
    if (cache_entry.get("checked_ym") or "") != now_dt.strftime("%Y-%m"):
        return True
    ttl_hours = EARLY_MONTH_TTL_HOURS if now_dt.day <= 10 else NORMAL_CACHE_TTL_HOURS
    return (now_ts - checked_ts) >= ttl_hours * 3600


def _fetch_one_profile(base_url: str, token: str, tag: str):
    if REQUEST_DELAY > 0:
        time.sleep(REQUEST_DELAY)
    data, outcome, err = api_get_live(base_url, token, f"/players/{quote(tag, safe='')}")
    return tag, data, outcome, err


@st.cache_data(ttl=LIVE_CACHE_TTL_SEC, show_spinner=False)
def fetch_live_leaderboard(_token: str, base_url: str) -> tuple[dict | None, str | None]:
    now_dt = datetime.now(timezone.utc)
    now_ts = int(now_dt.timestamp())
    now_ym = now_dt.strftime("%Y-%m")
    now_utc_iso = now_dt.isoformat()
    now_kst_str = now_dt.astimezone(KST).strftime("%Y-%m-%d %H:%M KST")

    lb_json, lb_outcome, lb_err = api_get_live(
        base_url, _token, "/locations/global/pathoflegend/players",
        params={"limit": LEADERBOARD_LIMIT},
    )
    if lb_outcome != "ok" or not isinstance(lb_json, dict):
        return None, f"실시간 리더보드 조회 실패 ({lb_err or lb_outcome})"

    rankings = lb_json.get("items") or []
    if not rankings:
        return None, "실시간 리더보드 응답이 비어 있습니다."

    shared = get_shared_profile_cache()
    seed_profile_cache_if_needed(shared, now_ts)

    with shared["lock"]:
        cache_snapshot = {k: dict(v) for k, v in shared["data"].items()}

    suspects_file = load_json_file(str(SUSPECTS_PATH)) or {}
    saved_map = suspects_file.get("players") if isinstance(suspects_file.get("players"), dict) else {}

    fetch_tags = []
    seen = set()
    for row in rankings:
        tag = row.get("tag", "")
        if not tag or tag in seen:
            continue
        seen.add(tag)
        if should_refresh_profile(cache_snapshot.get(tag), now_dt, now_ts):
            fetch_tags.append(tag)

    fetched: dict[str, tuple[dict | None, str, str | None]] = {}
    if fetch_tags:
        workers = max(1, min(MAX_WORKERS, len(fetch_tags)))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = [
                executor.submit(_fetch_one_profile, base_url, _token, tag)
                for tag in fetch_tags
            ]
            for fut in as_completed(futures):
                tag, profile, outcome, err = fut.result()
                fetched[tag] = (profile, outcome, err)

    cache_updates: dict[str, dict] = {}
    players_out = []

    for idx, row in enumerate(rankings, start=1):
        tag = row.get("tag", "")
        if not tag:
            continue
        name = row.get("name", "-")
        current_rank = row.get("rank", idx)
        current_score = row.get("eloRating")
        if current_score is None:
            current_score = row.get("trophies")
        clan_name = (row.get("clan") or {}).get("name", "-")
        royaleapi_url = f"https://royaleapi.com/player/{tag.lstrip('#')}"

        if tag in fetched:
            profile, outcome, _ = fetched[tag]
            if outcome == "ok" and isinstance(profile, dict):
                best_info = parse_best_stats(profile)
                cache_updates[tag] = {
                    **best_info,
                    "checked_ts": now_ts,
                    "checked_ym": now_ym,
                }
                profile_ok = True
                is_banned = False
            elif outcome == "not_found":
                prev_s = saved_map.get(tag)
                prev_c = cache_snapshot.get(tag)
                best_info = {
                    "best_rank_num": (prev_s or prev_c or {}).get("best_rank_num"),
                    "best_rank_source": "정지" if prev_s else "조회불가",
                    "best_score": (prev_s or prev_c or {}).get("best_score", "-"),
                }
                profile_ok = False
                is_banned = bool(prev_s)
            else:
                prev_s = saved_map.get(tag)
                prev_c = cache_snapshot.get(tag)
                best_info = {
                    "best_rank_num": (prev_s or prev_c or {}).get("best_rank_num"),
                    "best_rank_source": "오류",
                    "best_score": (prev_s or prev_c or {}).get("best_score", "-"),
                }
                profile_ok = False
                is_banned = False
        else:
            cached = cache_snapshot[tag]
            best_info = {
                "best_rank_num": cached.get("best_rank_num"),
                "best_rank_source": cached.get("best_rank_source", "없음"),
                "best_score": cached.get("best_score", "-"),
            }
            profile_ok = True
            is_banned = False

        players_out.append({
            "tag": tag,
            "name": name,
            "clan": clan_name,
            "current_rank": current_rank,
            "current_score": current_score,
            "best_rank_num": best_info["best_rank_num"],
            "best_rank_source": best_info["best_rank_source"],
            "best_score": best_info["best_score"],
            "profile_ok": profile_ok,
            "is_banned": is_banned,
            "royaleapi_url": royaleapi_url,
        })

    if cache_updates:
        with shared["lock"]:
            shared["data"].update(cache_updates)

    cache_hits = len(seen) - len(fetch_tags)
    return {
        "meta": {
            "updated_at_utc": now_utc_iso,
            "updated_at_kst": now_kst_str,
            "season_id": "live",
            "total_players": len(players_out),
            "cache_hits": cache_hits,
            "api_fetched": len(fetch_tags),
            "source_mode": "live",
        },
        "players": players_out,
    }, None


def lookup_single_tag(tag_input: str, token: str, base_url: str) -> tuple[dict | None, str, str | None]:
    clean = tag_input.strip().upper()
    if not clean.startswith("#"):
        clean = f"#{clean}"
    return api_get_live(base_url, token, f"/players/{quote(clean, safe='')}")


def matches_suspect_rule(
    best_rank_num: float | int | None,
    profile_ok: bool,
    include_low_rank: bool,
    threshold: int,
) -> bool:
    if not profile_ok:
        return False
    if best_rank_num is None or pd.isna(best_rank_num):
        return True
    if include_low_rank and float(best_rank_num) > threshold:
        return True
    return False


def build_display_df(df: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame({
        "상태": df["상태"],
        "닉네임": df["name"],
        "태그": df["tag"],
        "현재등수": pd.to_numeric(df["current_rank"], errors="coerce"),
        "현재점수": pd.to_numeric(df["current_score"], errors="coerce"),
        "최고등수": pd.to_numeric(df["best_rank_num"], errors="coerce"),
        "최고점수": df["best_score"],
        "리더보드": df["리더보드"].where(df["상태"] != "정지", "정지"),
        "클랜": df["clan"],
        "마지막확인": df["last_checked_kst"],
        "RoyaleAPI": df["royaleapi_url"],
    })


# Secrets 로드
secret_token = None
api_base_url = DEFAULT_BASE_URL
try:
    secret_token = (st.secrets.get("CR_API_TOKEN") or "").strip() or None
    api_base_url = (st.secrets.get("CR_API_BASE_URL") or DEFAULT_BASE_URL).strip().rstrip("/")
except Exception:
    secret_token = None

st.title("클래시 로얄 리더보드 AI 의심 계정 조회")

# 사이드바 컨트롤
with st.sidebar:
    st.header("실시간 갱신")
    if st.button("지금 갱신", use_container_width=True):
        fetch_live_leaderboard.clear()
        _load_json_cached.clear()
        st.session_state["_auto_tick_ts"] = time.time()
        st.rerun()

    auto_refresh = False
    if secret_token and hasattr(st, "fragment"):
        auto_refresh = st.toggle("자동 갱신 (2분마다)", value=False)
        if not auto_refresh:
            st.session_state.pop("_auto_tick_ts", None)
    elif not secret_token:
        st.caption("Streamlit Secrets에 `CR_API_TOKEN`을 넣으면 1~2분 실시간 API 모드가 켜집니다.")

    st.divider()
    st.header("필터 설정")
    st.caption("최고등수 없음(-) 계정은 무조건 AI 의심으로 분류됩니다.")
    include_low_rank = st.toggle(
        "최고등수 있지만 n등보다 낮음도 의심 리스트에 추가",
        value=True,
    )
    threshold = st.number_input(
        "기준 등수 n (1000~9999등)",
        min_value=1000,
        max_value=9999,
        value=1000,
        step=100,
        disabled=not include_low_rank,
    )
    view_mode = st.radio(
        "보기 모드",
        ["AI 의심 계정만", "정지 계정만", "저장된 AI 의심 누적", "전체 랭커"],
        index=0,
    )
    search_q = st.text_input("닉네임 또는 태그 검색", placeholder="예: Dino 또는 20YC")

    st.divider()
    st.subheader("단건 실시간 조회")
    if not secret_token:
        st.caption("Streamlit Secrets에 `CR_API_TOKEN`을 넣으면 태그 실시간 조회가 활성화됩니다.")
    else:
        tag_q = st.text_input("플레이어 태그", placeholder="#20YC22PLG2")
        if st.button("조회") and tag_q.strip():
            p, outcome, err = lookup_single_tag(tag_q, secret_token, api_base_url)
            if outcome == "ok" and isinstance(p, dict):
                info = parse_best_stats(p)
                b_num = info["best_rank_num"]
                b_text = f"#{b_num:,}" if isinstance(b_num, int) else "-"
                is_sus = matches_suspect_rule(b_num, True, include_low_rank, int(threshold))
                label = "AI 의심" if is_sus else "정상"
                st.success(f"[{label}] {p.get('name')} ({p.get('tag')})\n최고등수: {b_text} / 최고점수: {info['best_score']}")
            elif outcome == "not_found":
                st.error("정지 의심 (HTTP 404): 계정 정보를 불러올 수 없습니다.")
            else:
                st.error(f"조회 실패: {err}")

# 데이터 로드: 토큰 있으면 실시간 API 우선 -> 실패 시 저장 JSON 백업
lb_data = None
live_error = None
if secret_token:
    with st.spinner("실시간 리더보드 조회 중..."):
        lb_data, live_error = fetch_live_leaderboard(secret_token, api_base_url)

if not lb_data:
    if live_error:
        st.warning(f"{live_error} — 저장된 백업 데이터(`data/leaderboard.json`)로 표시합니다.")
    lb_data = load_json_file(str(LEADERBOARD_PATH))

if not lb_data:
    st.warning("표시할 데이터가 없습니다. Streamlit Secrets에 `CR_API_TOKEN`을 등록하거나 GitHub Actions를 실행해주세요.")
    st.stop()

suspects_data = load_json_file(str(SUSPECTS_PATH)) or {"meta": {}, "players": {}}
lb_meta = lb_data.get("meta", {})
s_meta = suspects_data.get("meta", {})
is_live_mode = lb_meta.get("source_mode") == "live"

lb_players = lb_data.get("players", [])
lb_df = pd.DataFrame(lb_players) if lb_players else pd.DataFrame()

saved_dict = suspects_data.get("players", {})
saved_list = list(saved_dict.values()) if isinstance(saved_dict, dict) else []
saved_df = pd.DataFrame(saved_list) if saved_list else pd.DataFrame()

# 리더보드 행 상태 계산
if not lb_df.empty:
    if "profile_ok" not in lb_df.columns:
        lb_df["profile_ok"] = lb_df["best_rank_source"] != "오류"
    if "is_banned" not in lb_df.columns:
        lb_df["is_banned"] = False
    lb_df["last_checked_kst"] = lb_meta.get("updated_at_kst", "-")
    lb_df["banned_detected_kst"] = ""
    lb_df["리더보드"] = "현재"

    if saved_dict:
        # 실시간 200 OK로 확인된 유저는 과거 정지 기록을 덮어쓰지 않음
        lb_df["is_banned"] = lb_df.apply(
            lambda r: bool(r.get("is_banned"))
            or (
                (not bool(r.get("profile_ok")))
                and bool(saved_dict.get(r["tag"], {}).get("is_banned"))
            ),
            axis=1,
        )
        lb_df["banned_detected_kst"] = lb_df["tag"].map(
            lambda t: saved_dict.get(t, {}).get("banned_detected_kst") or ""
        )

    def resolve_lb_status(row):
        if row["is_banned"]:
            return "정지"
        if not row["profile_ok"]:
            return "조회오류"
        if matches_suspect_rule(row["best_rank_num"], True, include_low_rank, int(threshold)):
            return "AI 의심"
        return "정상"

    lb_df["상태"] = lb_df.apply(resolve_lb_status, axis=1)

# 저장된 의심 누적 행 상태 계산
if not saved_df.empty:
    for col, default in (
        ("is_banned", False),
        ("on_leaderboard", False),
        ("last_checked_kst", "-"),
        ("banned_detected_kst", ""),
        ("current_rank", None),
        ("current_score", None),
        ("best_rank_num", None),
        ("best_score", "-"),
    ):
        if col not in saved_df.columns:
            saved_df[col] = default

    saved_df["banned_detected_kst"] = saved_df["banned_detected_kst"].fillna("")
    saved_df["리더보드"] = saved_df["on_leaderboard"].map({True: "현재", False: "이탈"})
    saved_df["상태"] = saved_df["is_banned"].map({True: "정지", False: "AI 의심"})

# 상단 요약 지표 (3칸)
total_lb = len(lb_df)
active_suspect_n = int((lb_df["상태"] == "AI 의심").sum()) if not lb_df.empty else 0
banned_total_n = int((saved_df["is_banned"] == True).sum()) if not saved_df.empty else 0  # noqa: E712
if not lb_df.empty:
    live_banned_extra = int(
        ((lb_df["상태"] == "정지") & (~lb_df["tag"].isin(saved_dict.keys()))).sum()
    )
    banned_total_n += live_banned_extra
saved_total_n = len(saved_df)

c1, c2, c3 = st.columns(3)
c1.metric("현재 리더보드", f"{total_lb}명")
c2.metric("현재 AI 의심", f"{active_suspect_n}명")
c3.metric("정지 감지 누적", f"{banned_total_n}명")

rule_text = "최고등수 없음(-)" + (f" + #{int(threshold):,} 초과" if include_low_rank else "만")
if is_live_mode:
    source_text = (
        f"**실시간 API ({LIVE_CACHE_TTL_SEC}초 캐시)** · "
        f"{lb_meta.get('updated_at_kst', '-')} "
        f"(프로필 API {lb_meta.get('api_fetched', 0)}회 / 캐시 {lb_meta.get('cache_hits', 0)}명)"
    )
else:
    source_text = f"**저장 JSON 백업** · {lb_meta.get('updated_at_kst', '-')}"

st.caption(
    f"{source_text} · 현재 필터: **{rule_text}** · "
    f"저장된 의심 누적: **{saved_total_n}명** (자동 저장 기준: 없음 + #{s_meta.get('save_threshold', 1000):,} 초과)"
)

# 보기 모드별 데이터 선택
if view_mode == "AI 의심 계정만":
    parts = []
    if not lb_df.empty:
        parts.append(lb_df[lb_df["상태"].isin(["AI 의심", "정지"])].copy())
    if not saved_df.empty:
        lb_tags = set(lb_df["tag"].tolist()) if not lb_df.empty else set()
        off_banned = saved_df[(saved_df["is_banned"] == True) & (~saved_df["tag"].isin(lb_tags))].copy()  # noqa: E712
        if not off_banned.empty:
            off_banned = off_banned[
                off_banned["best_rank_num"].apply(
                    lambda v: matches_suspect_rule(v, True, include_low_rank, int(threshold))
                )
            ]
            parts.append(off_banned)
    filtered = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    if not filtered.empty:
        filtered["_order"] = filtered["상태"].map({"정지": 0, "AI 의심": 1}).fillna(2)
        filtered["_rank"] = pd.to_numeric(filtered["current_rank"], errors="coerce")
        filtered = filtered.sort_values(["_order", "_rank"], ascending=[True, True], na_position="last")

elif view_mode == "정지 계정만":
    if not saved_df.empty:
        filtered = saved_df[saved_df["is_banned"] == True].copy()  # noqa: E712
        if not filtered.empty:
            filtered = filtered.sort_values("banned_detected_kst", ascending=False)
    else:
        filtered = pd.DataFrame()

elif view_mode == "저장된 AI 의심 누적":
    if not saved_df.empty:
        mask = saved_df["is_banned"].astype(bool) | saved_df["best_rank_num"].apply(
            lambda v: matches_suspect_rule(v, True, include_low_rank, int(threshold))
        )
        filtered = saved_df[mask].copy()
        if not filtered.empty:
            filtered["_order"] = filtered["상태"].map({"정지": 0, "AI 의심": 1}).fillna(2)
            filtered["_rank"] = pd.to_numeric(filtered["current_rank"], errors="coerce")
            filtered = filtered.sort_values(["_order", "_rank"], ascending=[True, True], na_position="last")
    else:
        filtered = pd.DataFrame()

else:  # 전체 랭커
    filtered = lb_df.copy()
    if not filtered.empty:
        filtered["_rank"] = pd.to_numeric(filtered["current_rank"], errors="coerce")
        filtered = filtered.sort_values("_rank", ascending=True, na_position="last")

# 검색 필터 적용
if not filtered.empty and search_q.strip():
    q = search_q.strip().lower()
    filtered = filtered[
        filtered["name"].astype(str).str.lower().str.contains(q, na=False)
        | filtered["tag"].astype(str).str.lower().str.contains(q, na=False)
    ]

if filtered.empty:
    if view_mode == "정지 계정만":
        st.info("아직 정지(HTTP 404 조회 불가)로 감지된 계정이 없습니다.")
    elif view_mode == "저장된 AI 의심 누적":
        if not SUSPECTS_PATH.exists():
            st.info("아직 `data/suspects.json`이 생성되지 않았습니다. GitHub Actions를 한 번 실행해주세요.")
        else:
            st.info("`data/suspects.json`은 생성되었지만, 현재 조건에 맞는 저장된 의심 계정이 0명입니다.")
    else:
        st.info("조건에 해당하는 계정이 없습니다.")
else:
    display_df = build_display_df(filtered)
    st.dataframe(
        display_df,
        use_container_width=True,
        hide_index=True,
        height=640,
        column_config={
            "현재등수": st.column_config.NumberColumn("현재등수", format="#%.0f"),
            "현재점수": st.column_config.NumberColumn("현재점수", format="%.0f"),
            "최고등수": st.column_config.NumberColumn("최고등수", format="#%.0f"),
            "RoyaleAPI": st.column_config.LinkColumn("프로필", display_text="열기"),
        },
    )

    csv_bytes = display_df.to_csv(index=False).encode("utf-8-sig")
    file_suffix = {
        "AI 의심 계정만": "suspects",
        "정지 계정만": "banned",
        "저장된 AI 의심 누적": "saved_suspects",
        "전체 랭커": "all",
    }[view_mode]
    st.download_button(
        "현재 표 CSV 다운로드",
        data=csv_bytes,
        file_name=f"cr_ai_{file_suffix}_{lb_meta.get('season_id', 'latest')}.csv",
        mime="text/csv",
    )

# 선택형 2분 자동 갱신 워처
if auto_refresh and secret_token and hasattr(st, "fragment"):
    @st.fragment(run_every=120)
    def _auto_refresh_watcher():
        now_ts = time.time()
        last_ts = st.session_state.get("_auto_tick_ts")
        if last_ts is None:
            st.session_state["_auto_tick_ts"] = now_ts
            return
        if now_ts - last_ts >= 100:
            st.session_state["_auto_tick_ts"] = now_ts
            fetch_live_leaderboard.clear()
            st.rerun()

    _auto_refresh_watcher()
