import json
from pathlib import Path
from urllib.parse import quote

import pandas as pd
import requests
import streamlit as st

st.set_page_config(page_title="CR 리더보드 AI 의심 계정 조회", layout="wide")

DATA_DIR = Path(__file__).parent / "data"
LEADERBOARD_PATH = DATA_DIR / "leaderboard.json"
SUSPECTS_PATH = DATA_DIR / "suspects.json"
DEFAULT_BASE_URL = "https://proxy.royaleapi.dev/v1"


@st.cache_data(ttl=300)
def load_json_file(path_str: str) -> dict | None:
    path = Path(path_str)
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def lookup_single_tag(tag_input: str, token: str) -> dict:
    clean = tag_input.strip().upper()
    if not clean.startswith("#"):
        clean = f"#{clean}"
    res = requests.get(
        f"{DEFAULT_BASE_URL}/players/{quote(clean, safe='')}",
        headers={"Authorization": f"Bearer {token}"},
        timeout=12,
    )
    res.raise_for_status()
    return res.json()


def parse_single_best(profile: dict) -> tuple[int | None, str, str]:
    ranks = []
    for k in ("bestPathOfLegendSeasonResult", "lastPathOfLegendSeasonResult"):
        r = (profile.get(k) or {}).get("rank")
        if isinstance(r, int) and r > 0:
            ranks.append((r, "현"))
    ls = profile.get("leagueStatistics") or {}
    for k in ("bestSeason", "previousSeason"):
        r = (ls.get(k) or {}).get("rank")
        if isinstance(r, int) and r > 0:
            ranks.append((r, "구"))

    if ranks:
        ranks.sort(key=lambda x: (x[0], 0 if x[1] == "현" else 1))
        best_rank_num = ranks[0][0]
        best_rank_text = f"#{best_rank_num:,}" + ("(구)" if ranks[0][1] == "구" else "")
    else:
        best_rank_num = None
        best_rank_text = "-"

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

    return best_rank_num, best_rank_text, best_score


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
        "기록구분": df["best_rank_source"],
        "최고점수": df["best_score"],
        "리더보드": df["리더보드"],
        "클랜": df["clan"],
        "마지막확인": df["last_checked_kst"],
        "정지감지": df["banned_detected_kst"],
        "RoyaleAPI": df["royaleapi_url"],
    })


st.title("클래시 로얄 리더보드 AI 의심 계정 조회")

lb_data = load_json_file(str(LEADERBOARD_PATH))
if not lb_data:
    st.warning("아직 수집된 `data/leaderboard.json` 파일이 없습니다. 먼저 GitHub Actions를 실행해주세요.")
    st.stop()

suspects_data = load_json_file(str(SUSPECTS_PATH)) or {"meta": {}, "players": {}}
lb_meta = lb_data.get("meta", {})
s_meta = suspects_data.get("meta", {})

# 현재 리더보드 테이블 정규화
lb_players = lb_data.get("players", [])
lb_df = pd.DataFrame(lb_players) if lb_players else pd.DataFrame()

# 저장된 의심 누적 테이블 정규화
saved_dict = suspects_data.get("players", {})
saved_list = list(saved_dict.values()) if isinstance(saved_dict, dict) else []
saved_df = pd.DataFrame(saved_list) if saved_list else pd.DataFrame()

# 사이드바 필터
with st.sidebar:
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
    secret_token = None
    try:
        secret_token = st.secrets.get("CR_API_TOKEN")
    except Exception:
        secret_token = None

    if not secret_token:
        st.caption("Streamlit Secrets에 `CR_API_TOKEN`을 넣으면 태그 실시간 조회가 활성화됩니다.")
    else:
        tag_q = st.text_input("플레이어 태그", placeholder="#20YC22PLG2")
        if st.button("조회") and tag_q.strip():
            try:
                p = lookup_single_tag(tag_q, secret_token)
                b_num, b_text, b_score = parse_single_best(p)
                is_sus = matches_suspect_rule(b_num, True, include_low_rank, int(threshold))
                label = "AI 의심" if is_sus else "정상"
                st.success(f"[{label}] {p.get('name')} ({p.get('tag')})\n최고등수: {b_text} / 최고점수: {b_score}")
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code == 404:
                    st.error("정지 의심 (HTTP 404): 계정 정보를 불러올 수 없습니다.")
                else:
                    st.error(f"조회 실패: {e}")
            except Exception as e:
                st.error(f"조회 실패: {e}")

# 리더보드 행 상태 계산 (기존 JSON 호환 포함)
if not lb_df.empty:
    if "profile_ok" not in lb_df.columns:
        lb_df["profile_ok"] = lb_df["best_rank_source"] != "오류"
    if "is_banned" not in lb_df.columns:
        lb_df["is_banned"] = False
    lb_df["last_checked_kst"] = lb_meta.get("updated_at_kst", "-")
    lb_df["banned_detected_kst"] = ""
    lb_df["리더보드"] = "현재"

    # saved_dict에 정지 기록이 있으면 반영
    if saved_dict:
        lb_df["is_banned"] = lb_df.apply(
            lambda r: bool(r.get("is_banned")) or bool(saved_dict.get(r["tag"], {}).get("is_banned")),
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
        ("best_rank_source", "없음"),
        ("best_score", "-"),
    ):
        if col not in saved_df.columns:
            saved_df[col] = default

    saved_df["banned_detected_kst"] = saved_df["banned_detected_kst"].fillna("")
    saved_df["리더보드"] = saved_df["on_leaderboard"].map({True: "현재", False: "이탈"})

    def resolve_saved_status(row):
        if row["is_banned"]:
            return "정지"
        return "AI 의심"

    saved_df["상태"] = saved_df.apply(resolve_saved_status, axis=1)

# 상단 요약 지표
total_lb = len(lb_df)
active_suspect_n = int((lb_df["상태"] == "AI 의심").sum()) if not lb_df.empty else 0
banned_total_n = int((saved_df["is_banned"] == True).sum()) if not saved_df.empty else 0  # noqa: E712
saved_total_n = len(saved_df)

c1, c2, c3, c4 = st.columns(4)
c1.metric("현재 리더보드", f"{total_lb}명")
c2.metric("현재 AI 의심", f"{active_suspect_n}명")
c3.metric("정지 감지 누적", f"{banned_total_n}명")
c4.metric("마지막 갱신", lb_meta.get("updated_at_kst", "-"))

rule_text = "최고등수 없음(-)" + (f" + #{int(threshold):,} 초과" if include_low_rank else "만")
st.caption(
    f"시즌: `{lb_meta.get('season_id', '-')}` · "
    f"현재 필터: **{rule_text}** · "
    f"저장된 의심 누적: **{saved_total_n}명** (자동 저장 기준: 없음 + #{s_meta.get('save_threshold', 1000):,} 초과)"
)

# 보기 모드별 데이터 선택
if view_mode == "AI 의심 계정만":
    parts = []
    if not lb_df.empty:
        lb_sus = lb_df[lb_df["상태"].isin(["AI 의심", "정지"])].copy()
        parts.append(lb_sus)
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
    elif view_mode == "저장된 AI 의심 누적" and saved_df.empty:
        st.info("아직 `data/suspects.json`이 생성되지 않았습니다. GitHub Actions를 한 번 실행해주세요.")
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
